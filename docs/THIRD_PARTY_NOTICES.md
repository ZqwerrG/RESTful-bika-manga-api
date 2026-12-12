# 第三方代码声明

`cloud-functions/pica.py` 中的协议常量、签名生成和请求头，以及漫画详情、章节分页、图片
fileServer 路径规则，参照 JUKOMU 的 PicaComic-Api-Java 移植为 Python。

- 上游：https://github.com/JUKOMU/PicaComic-Api-Java
- 参考提交：`4858eac46177846c5f6c093028699bfc9250db92`
- 主要来源：`PicaConstants.java`、`PicaCryptoTool.java`、`DefaultPicaClient.java`、`PicaParser.java`、`PicaImage.java`
- 许可：MIT

以下保留上游许可原文：

```text
MIT License

Copyright (c) 2026 JUKOMU

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
