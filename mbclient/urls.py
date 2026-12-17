"""Region -> URL mapping (subset of mbapi2020 helper.UrlHelper)."""

from __future__ import annotations

from .const import (
    LOGIN_APP_ID_CN,
    LOGIN_APP_ID_EU,
    LOGIN_BASE_URI,
    LOGIN_BASE_URI_CN,
    REGION_APAC,
    REGION_CHINA,
    REGION_NORAM,
    REST_API_BASE,
    REST_API_BASE_CN,
    REST_API_BASE_NA,
    REST_API_BASE_PA,
    WEBSOCKET_API_BASE,
    WEBSOCKET_API_BASE_CN,
    WEBSOCKET_API_BASE_NA,
)


class UrlHelper:
    """Static URL helpers per region."""

    @staticmethod
    def Rest_url(region: str) -> str:
        return {
            REGION_APAC: REST_API_BASE_PA,
            REGION_CHINA: REST_API_BASE_CN,
            REGION_NORAM: REST_API_BASE_NA,
        }.get(region, REST_API_BASE)

    @staticmethod
    def Websocket_url(region: str) -> str:
        return {
            REGION_APAC: WEBSOCKET_API_BASE_NA,
            REGION_CHINA: WEBSOCKET_API_BASE_CN,
            REGION_NORAM: WEBSOCKET_API_BASE_NA,
        }.get(region, WEBSOCKET_API_BASE)

    @staticmethod
    def Login_Base_Url(region: str) -> str:
        return LOGIN_BASE_URI_CN if region == REGION_CHINA else LOGIN_BASE_URI

    @staticmethod
    def Login_App_Id(region: str) -> str:
        return LOGIN_APP_ID_CN if region == REGION_CHINA else LOGIN_APP_ID_EU
