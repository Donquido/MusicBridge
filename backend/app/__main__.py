import os

import uvicorn

from app.config import Settings
from app.main import create_app

if __name__ == "__main__":
    settings = Settings()
    uvicorn.run(
        create_app(settings),
        host=os.environ.get("APP_HOST", "127.0.0.1"),
        port=settings.app_port,
        workers=1,
        access_log=False,
        log_config=None,
    )
