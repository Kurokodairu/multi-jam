from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


_ROOT_ENV = str(Path(__file__).resolve().parents[2] / ".env")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", _ROOT_ENV),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_port: int = 8080
    public_url: str = "http://localhost:8080"
    public_host: str = ""

    spotify_client_id: str = ""
    spotify_client_secret: str = ""
    odesli_api_key: str = ""

    pot_provider_url: str = ""
    mediamtx_rtsp_url: str = "rtsp://mediamtx:8554"
    mediamtx_hls_url: str = "http://mediamtx:8888"
    mediamtx_webrtc_url: str = "http://mediamtx:8889"
    enable_mediamtx: bool = False

    default_crossfade_seconds: float = 6.0
    target_lufs: float = -14.0

    audio_cache_dir: str = "./data/cache"
    audio_cache_max_mb: int = 500
    data_dir: str = "./data"
    static_dir: str = "../web/dist"

    def ensure_dirs(self) -> None:
        Path(self.audio_cache_dir).mkdir(parents=True, exist_ok=True)
        Path(self.data_dir).mkdir(parents=True, exist_ok=True)


settings = Settings()
