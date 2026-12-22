import os
from pydantic import BaseModel
from functools import lru_cache
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

class Settings(BaseModel):
    supabase_url: str = os.getenv("SUPABASE_URL", "")
    supabase_service_role_key: str = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    google_search_api_key: str = os.getenv("GOOGLE_SEARCH_API_KEY", "")
    google_search_cx: str = os.getenv("GOOGLE_SEARCH_CX", "")

    paddle_api_key: str = os.getenv("PADDLE_API_KEY", "")
    paddle_client_token: str = os.getenv("PADDLE_CLIENT_TOKEN", "")
    paddle_webhook_secret: str = os.getenv("PADDLE_WEBHOOK_SECRET", "")
    paddle_product_id: str = os.getenv("PADDLE_PRODUCT_ID", "")
    # "sandbox" or "production" — selects the API base URL and Paddle.js environment.
    paddle_environment: str = os.getenv("PADDLE_ENVIRONMENT", "sandbox")

    # Weekly scheduled scrape — "Run now" dispatches this GitHub workflow.
    # Fine-grained PAT, Actions: read & write on the scraper repo only.
    github_dispatch_token: str = os.getenv("GITHUB_DISPATCH_TOKEN", "")
    github_scraper_repo: str = os.getenv("GITHUB_SCRAPER_REPO", "VynexManagement/Vynex-scrapper")
    github_workflow_file: str = os.getenv("GITHUB_WORKFLOW_FILE", "weekly-scrape.yml")
    github_workflow_ref: str = os.getenv("GITHUB_WORKFLOW_REF", "main")

    class Config:
        extra = "ignore"


@lru_cache()
def get_settings() -> Settings:
    return Settings()
