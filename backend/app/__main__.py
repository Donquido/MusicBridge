import uvicorn

from app.config import Settings
from app.main import create_app

if __name__ == "__main__":
    settings = Settings()
    uvicorn.run(
        create_app(settings),
        host="127.0.0.1",
        port=settings.app_port,
        access_log=False,
        log_config=None,
    )
