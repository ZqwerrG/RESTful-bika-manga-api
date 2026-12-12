"""REST routes for PicaComic, with the shared bounded image runtime."""
import hashlib
import json
import os
import re

from flask import g, jsonify, request

from pica import cache_identity, client, credentials
from runtime import ApiError, create_app, memoize, public_url, serve

app = create_app(__name__)
app.debug = False


class WSGIPathFixMiddleware:
    """Normalize Unicode paths emitted by some Serverless runtimes to PEP 3333."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        for key in ("PATH_INFO", "QUERY_STRING", "SCRIPT_NAME"):
            value = environ.get(key)
            if not value:
                continue
            try:
                value.encode("latin1")
            except UnicodeEncodeError:
                environ[key] = value.encode("utf-8").decode("latin1")
        return self.wsgi_app(environ, start_response)


app.wsgi_app = WSGIPathFixMiddleware(app.wsgi_app)
SOURCE_ENDPOINTS = {
    "get_album_info", "get_album_cover", "get_stable_cover", "get_search",
    "get_photo_chapter", "get_photo_page", "stable_episode", "stable_episode_versioned",
}


@app.before_request
def source_context():
    if request.endpoint in SOURCE_ENDPOINTS:
        g.source_identity = cache_identity()
        g.private_source = credentials()[0] != "anonymous"


def comic_id(value):
    # Pica IDs are strings (normally MongoDB ObjectIds), rather than Bili integers.
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise ApiError(400, "无效的漫画 ID")
    return value


def positive(value, label):
    try:
        number = int(value)
    except (ValueError, TypeError):
        raise ApiError(502, "哔咔返回了无效的" + label) from None
    if number < 1:
        raise ApiError(502, "哔咔返回了无效的" + label)
    return number


def paged_items(path, field):
    """Read every upstream page without truncating at 20 episodes / 40 images."""
    expected_pages = None
    page = 1
    while True:
        result = client.request("GET", path, params={"page": page})
        block = result.get(field)
        if not isinstance(block, dict) or not isinstance(block.get("docs"), list):
            raise ApiError(502, "哔咔分页数据格式无效")
        actual_page = positive(block.get("page", page), "分页页码")
        # Empty collections may report pages=0.
        raw_pages = block.get("pages", 1)
        if raw_pages in (0, "0") and not block["docs"] and page == 1:
            pages = 1
        else:
            pages = positive(raw_pages, "分页总数")
        if actual_page != page or pages < page:
            raise ApiError(502, "哔咔分页页码不一致")
        if expected_pages is not None and pages != expected_pages:
            raise ApiError(409, "哔咔内容分页已变更，请重新获取")
        if pages > 10000:
            raise ApiError(413, "哔咔分页数量超过处理上限")
        expected_pages = pages
        if any(not isinstance(item, dict) for item in block["docs"]):
            raise ApiError(502, "哔咔列表数据格式无效")
        yield result, block["docs"]
        if page == pages:
            break
        if not block["docs"]:
            raise ApiError(502, "哔咔分页数据不完整")
        page += 1


@memoize(600)
def get_comic_detail(item_id):
    result = client.request("GET", f"comics/{comic_id(item_id)}")
    detail = result.get("comic")
    if not isinstance(detail, dict) or not detail.get("_id"):
        raise ApiError(502, "哔咔漫画详情格式无效")
    return detail


@memoize(600)
def get_episodes(item_id):
    episodes, ids, orders = [], set(), set()
    for _, docs in paged_items(f"comics/{comic_id(item_id)}/eps", "eps"):
        for episode in docs:
            episode_id = episode.get("_id") or episode.get("id")
            order = positive(episode.get("order"), "章节序号")
            if not isinstance(episode_id, str) or not episode_id or episode_id in ids or order in orders:
                raise ApiError(409, "哔咔章节索引已变更，请重新获取")
            ids.add(episode_id)
            orders.add(order)
            episodes.append({**episode, "_id": episode_id, "order": order})
    return sorted(episodes, key=lambda episode: episode["order"])


@memoize(600)
def chapter_content(item_id, order):
    images, episode = [], None
    for result, docs in paged_items(f"comics/{comic_id(item_id)}/order/{order}/pages", "pages"):
        current = result.get("ep")
        if not isinstance(current, dict) or not (current.get("_id") or current.get("id")):
            raise ApiError(502, "哔咔章节信息缺失")
        current_id = current.get("_id") or current.get("id")
        if episode is None:
            episode = {**current, "_id": current_id}
        elif current_id != episode["_id"]:
            raise ApiError(409, "哔咔章节已变更，请重新获取")
        for doc in docs:
            media = doc.get("media")
            if not isinstance(media, dict) or not media.get("path") or not media.get("fileServer"):
                raise ApiError(502, "哔咔章节图片信息缺失")
            images.append(media)
    return {"episode": episode, "images": images}


def resolve_chapter(item_id, chapter):
    if chapter < 1:
        raise ApiError(400, "章节从 1 开始")
    episodes = get_episodes(item_id)
    if chapter > len(episodes):
        raise ApiError(404, "章节不存在")
    episode = episodes[chapter - 1]
    content = chapter_content(item_id, episode["order"])
    if content["episode"]["_id"] != episode["_id"]:
        raise ApiError(409, "哔咔章节顺序已变更，请重新获取")
    return episode, content["images"]


def content_token(content):
    # Identity follows chapter ID + ordered file paths, independent of CDN host.
    value = [content["episode"]["_id"], [image["path"] for image in content["images"]]]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()[:16]


def cover_response(item_id):
    comic_id(item_id)
    def load():
        detail = get_comic_detail(item_id)
        return client.fetch_image(detail.get("thumb"))
    return serve(["pica-cover", item_id], load, default=200, ttl=3600)


def episode_response(item_id, order, page, version=None):
    comic_id(item_id)
    if order < 1 or page < 1:
        raise ApiError(400, "章节和页码从 1 开始")
    def load():
        content = chapter_content(item_id, order)
        if version is not None and version != content_token(content):
            raise ApiError(404, "图片内容版本已变更，请重新获取章节列表")
        if page > len(content["images"]):
            raise ApiError(404, "图片页码不存在")
        return client.fetch_image(content["images"][page - 1])
    return serve(["pica-episode", item_id, order, version, page], load, ttl=600)


@app.get("/")
@app.get("/health")
def read_root():
    return jsonify(status="ok", source="PicaComic")


@app.get("/debug/headers")
def debug_headers():
    sensitive = {"cookie", "authorization", "proxy-authorization", "x-api-key"}
    return jsonify(
        resolved_api_url=public_url(),
        headers={key: "[redacted]" if key.lower() in sensitive else value
                 for key, value in request.headers.items()},
    )


@app.get("/config")
def config():
    return jsonify({"PicaComic": {
        "name": "哔咔漫画",
        "apiUrl": public_url(),
        "detailPath": "/album/<id>",
        "photoPath": "/photo/<id>/chapter/<chapter>",
        "searchPath": "/search/<text>/<page>",
        "type": "pica",
        "idType": "string",
        "lvgl": True,
    }})


@app.get("/album/<item_id>")
def get_album_info(item_id):
    detail = get_comic_detail(comic_id(item_id))
    episodes = get_episodes(item_id)
    page_count = 0
    if episodes:
        _, images = resolve_chapter(item_id, 1)
        page_count = len(images)
    tags = list(dict.fromkeys((detail.get("categories") or []) + (detail.get("tags") or [])))
    return jsonify(
        item_id=item_id,
        name=detail.get("title") or "",
        page_count=page_count,
        views=detail.get("totalViews") or detail.get("viewsCount") or 0,
        cover=f"{public_url()}/image/cover/{item_id}/cover.jpg",
        tags=tags,
        total_chapters=len(episodes),
        author=detail.get("author") or "",
        description=detail.get("description") or "",
        total_pages=detail.get("pagesCount") or 0,
    )


@app.get("/album/<item_id>/cover")
def get_album_cover(item_id):
    return cover_response(item_id)


@app.get("/image/cover/<item_id>/<filename>")
def get_stable_cover(item_id, filename):
    return cover_response(item_id)


@app.get("/search/<value>")
@app.get("/search/<value>/<int:client_page>")
def get_search(value, client_page=1):
    if client_page < 1:
        raise ApiError(400, "搜索页码从 1 开始")
    sort = request.args.get("sort", "dd")
    if sort not in ("dd", "da", "ld", "vd"):
        raise ApiError(400, "无效的搜索排序")
    result = search_comics(value, client_page, sort)
    docs = result.get("docs")
    if not isinstance(docs, list) or any(not isinstance(item, dict) for item in docs):
        raise ApiError(502, "哔咔搜索结果格式无效")
    try:
        pages = int(result.get("pages", 0))
    except (TypeError, ValueError):
        raise ApiError(502, "哔咔搜索分页格式无效") from None
    results = []
    for item in docs:
        item_id = comic_id(str(item.get("_id") or item.get("id") or ""))
        results.append({
            "comic_id": item_id,
            "title": item.get("title") or "",
            "cover_url": f"{public_url()}/image/cover/{item_id}/cover.jpg",
            "pages": item.get("pagesCount") or 0,
        })
    return jsonify(page=client_page, has_more=client_page < pages, results=results)


@memoize(30)
def search_comics(keyword, page, sort):
    # Flask decodes the path once; do not unquote literal percent sequences again.
    result = client.request("POST", "comics/advanced-search",
                            body={"keyword": keyword, "sort": sort}, params={"page": page})
    block = result.get("comics")
    if not isinstance(block, dict):
        raise ApiError(502, "哔咔搜索结果缺失")
    return block


@app.get("/photo/<item_id>/chapter/<int:chapter>")
def get_photo_chapter(item_id, chapter):
    episode, images = resolve_chapter(comic_id(item_id), chapter)
    content = {"episode": episode, "images": images}
    version = content_token(content)
    base = f"{public_url()}/image/episode/{item_id}/{episode['order']}/{version}"
    return jsonify(
        title=episode.get("title") or f"第 {chapter} 章",
        images=[{"url": f"{base}/{page}"} for page in range(1, len(images) + 1)],
    )


@app.get("/photo/<item_id>/chapter/<int:chapter>/<path:page>")
def get_photo_page(item_id, chapter, page):
    comic_id(item_id)
    if chapter < 1:
        raise ApiError(400, "章节从 1 开始")
    match = re.fullmatch(r"([1-9]\d*)(?:\.jpg)?", page)
    if not match:
        raise ApiError(400, "无效页码")
    number = int(match[1])
    def load():
        _, images = resolve_chapter(item_id, chapter)
        if number > len(images):
            raise ApiError(404, "图片页码不存在")
        return client.fetch_image(images[number - 1])
    return serve(["pica-page", item_id, chapter, number], load, ttl=600)


@app.get("/image/episode/<item_id>/<int:order>/<int:page>")
def stable_episode(item_id, order, page):
    return episode_response(item_id, order, page)


@app.get("/image/episode/<item_id>/<int:order>/<version>/<int:page>")
def stable_episode_versioned(item_id, order, version, page):
    if not re.fullmatch(r"[a-f0-9]{16}", version):
        raise ApiError(400, "无效的图片内容版本")
    return episode_response(item_id, order, page, version)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "3003")))
