import httpx

from .backend import api, pages, remember_shows, slug_for
from .settings import settings


class MedusaClient:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self.headers = {"x-api-key": self.api_key, "Content-Type": "application/json"}

    async def get_system_config(self):
        from .backend import config

        return await config(self.api_key)

    async def get_all_series(self):
        shows = await pages(self.api_key, "series", detailed="false")
        remember_shows(self.api_key, shows)
        return shows

    async def get_series_by_id(self, series_id):
        slug = slug_for(self.api_key, series_id)
        return await api(self.api_key, "GET", "series/" + slug, params={"detailed": "true"})

    async def get_episodes(self, target_id):
        slug = slug_for(self.api_key, target_id)
        return await pages(self.api_key, f"series/{slug}/episodes", detailed="false")

    async def get_raw_logs(self):
        return await api(self.api_key, "GET", "log", params={"raw": "true"})

    async def browser(self, params):
        await self.get_system_config()
        async with httpx.AsyncClient(
            base_url=settings.medusa_url, timeout=settings.timeout
        ) as client:
            if settings.medusa_username and settings.medusa_password:
                await client.post(
                    "/login/",
                    data={
                        "username": settings.medusa_username,
                        "password": settings.medusa_password,
                    },
                )
            response = await client.get("/browser/", params=params, headers=self.headers)
            return response.raise_for_status().json()
