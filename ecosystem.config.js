module.exports = {
  apps: [
    {
      name: "crawler-sidecar",
      script: "run.py",
      interpreter: "./.venv/bin/python",
      cwd: "/Users/sun/codebase/projects/crawler-sidecar",
      autorestart: true,
      min_uptime: "10s",
      max_restarts: 10,
      restart_delay: 5000,
      env: {
        CRAWLER_SIDECAR_HOST: "127.0.0.1",
        CRAWLER_SIDECAR_PORT: "8313",
        CRAWLER_CDP_URL: "http://127.0.0.1:9222",
      },
    },
  ],
};
