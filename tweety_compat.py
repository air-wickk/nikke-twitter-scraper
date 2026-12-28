import re

from bs4 import BeautifulSoup
from tweety.http import MIGRATION_REGEX, Request

try:
    from tweety.transaction import find_on_demand_file
except ImportError:
    from tweety.transaction import ON_DEMAND_FILE_REGEX

    def find_on_demand_file(text):
        return ON_DEMAND_FILE_REGEX.search(text)


def patch_tweety_home_page_fallback():
    if getattr(Request.get_home_html, "_idv_home_page_patch", False):
        return

    async def get_home_html_with_fallback(self):
        headers = self._get_request_headers()
        headers.pop("authorization", None)

        try:
            response = await self._session.request(
                method="GET",
                url="https://x.com/?mx=2",
                headers=headers,
            )

            if response.status_code not in range(200, 300):
                response = await self._session.request(
                    method="GET",
                    url=self._builder.URL_HOME_PAGE,
                    headers=headers,
                )

            home_page = BeautifulSoup(response.content, "html.parser")
            migration_url = home_page.select_one(
                "meta[http-equiv='refresh']"
            )
            migration_redirect = (
                re.search(MIGRATION_REGEX, str(migration_url))
                or re.search(MIGRATION_REGEX, str(response.content))
            )

            if migration_redirect:
                response = await self._session.request(
                    method="GET",
                    url=migration_redirect.group(0),
                    headers=headers,
                )
                home_page = BeautifulSoup(response.content, "html.parser")

            migration_form = (
                home_page.select_one("form[name='f']")
                or home_page.select_one(
                    "form[action='https://x.com/x/migrate']"
                )
            )
            if migration_form:
                url = migration_form.attrs.get(
                    "action",
                    "https://x.com/x/migrate",
                )
                method = migration_form.attrs.get("method", "POST")
                request_payload = {
                    field.get("name"): field.get("value")
                    for field in migration_form.select("input")
                }
                response = await self._session.request(
                    method=method,
                    url=url,
                    data=request_payload,
                    headers=headers,
                )
                home_page = BeautifulSoup(response.content, "html.parser")

            if not find_on_demand_file(str(home_page)):
                response = await self._session.request(
                    method="GET",
                    url="https://x.com/home",
                    headers=headers,
                )
                if response.status_code in range(200, 300):
                    home_page = BeautifulSoup(response.content, "html.parser")

        except Exception as error:
            raise ValueError(
                f"Unable to get Twitter Home Page: {error}"
            ) from error

        return home_page

    get_home_html_with_fallback._idv_home_page_patch = True
    Request.get_home_html = get_home_html_with_fallback


patch_tweety_home_page_fallback()
