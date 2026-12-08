module.exports = {
  apps: [
    {
      name: "crawler-sidecar",
      script: "run.py",
      interpreter: "/Users/sun/codebase/projects/crawler-sidecar/.venv/bin/python",
      cwd: "/Users/sun/codebase/projects/crawler-sidecar",
      autorestart: true,
      watch: false,
      min_uptime: "10s",
      max_restarts: 10,
      restart_delay: 5000,
      kill_timeout: 5000,
      max_memory_restart: "512M",
      out_file: "/Users/sun/codebase/projects/crawler-sidecar/logs/pm2-out.log",
      error_file: "/Users/sun/codebase/projects/crawler-sidecar/logs/pm2-err.log",
      merge_logs: true,
      env: {
        CRAWLER_SIDECAR_HOST: "127.0.0.1",
        CRAWLER_SIDECAR_PORT: "8313",
        CRAWLER_CDP_URL: "http://127.0.0.1:9222",
        PYTHONUNBUFFERED: "1",
      },
    },
  ],
};
