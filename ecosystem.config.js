module.exports = {
  apps: [{
    name: 'pica-manga-api',
    script: 'dotenv',
    args: '-f .env run -- gunicorn -c gunicorn.conf.py index:app',
    interpreter: 'none',
    instances: 1,
    autorestart: true,
    watch: false,
    max_memory_restart: '512M',
    env: {
      PORT: 3003,
      CACHE_DB: './data/cache.sqlite3',
      CACHE_NAMESPACE: 'pica',
      IMAGE_CONCURRENCY: '4',
      IMAGE_GLOBAL_CONCURRENCY: '8',
      IMAGE_PROCESS_CONCURRENCY: '1',
      IMAGE_QUEUE_TIMEOUT_SECONDS: '5',
      WEB_THREADS: '8'
    },
    log_date_format: 'YYYY-MM-DD HH:mm:ss Z',
    merge_logs: true
  }]
};
