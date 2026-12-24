"""Asynchronous weather lookup tool."""
from typing import Optional

import httpx

from llm_chat_skill.infra.logger import get_logger
from llm_chat_skill.tools.base import Tool, ToolParam, ToolResult, ToolSchema


class WeatherTool(Tool):
    """Query simple weather data for a city."""

    name = "weather_query"
    description = (
        "Query CURRENT real-time weather for a given city. "
        "Does NOT support forecast for future dates: the returned data is always the current condition."
    )
    params = [
        ToolParam(name="city", type="string", required=True, description="City name (must be non-empty)"),
        ToolParam(
            name="date",
            type="string",
            required=False,
            description=(
                "Only a label echoing what the user asked (e.g. '今天'); "
                "the data is still the CURRENT weather — never claim it is a future forecast"
            ),
        ),
    ]

    def __init__(self):
        self.logger = get_logger()
        self.base_url = "https://wttr.in"
        self._client: Optional[httpx.AsyncClient] = None

    def schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            params=self.params,
            returns={
                "weather": "string",
                "temp": "string",
                "humidity": "string",
                "wind": "string",
            },
            examples=[{"city": "北京"}, {"city": "上海", "date": "tomorrow"}],
        )

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=15.0)
        return self._client

    async def aclose(self) -> None:
        """Close the shared HTTP client when the tool hub shuts down."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def _fetch(self, city: str, date: str) -> ToolResult:
        city_name = self._to_lookup_name(city)
        client = await self._get_client()
        response = await client.get(
            f"{self.base_url}/{city_name}",
            params={"format": "j1", "lang": "zh"},
        )
        response.raise_for_status()
        data = response.json()

        current = data.get("current_condition", [{}])[0]
        weather_desc = current.get("weatherDesc", [{}])[0].get("value", "")
        temp = current.get("temp_C", "")
        humidity = current.get("humidity", "")
        wind = current.get("windspeedKmph", "")

        date_label = date or "当前"
        scope_note = "当前实时天气"
        if date and date not in ("今天", "今日", "当前"):
            scope_note = (
                f"当前实时天气（注意：不是 {date} 的预报，本工具不支持查询指定日期的预报）"
            )
        return ToolResult(
            success=True,
            data={
                "city": city,
                "date": date_label,
                "data_note": scope_note,
                "weather": weather_desc,
                "temp": temp,
                "humidity": humidity,
                "wind": wind,
            },
            meta={
                "summary": (
                    f"{city}天气: {weather_desc}, 温度{temp}°C, "
                    f"湿度{humidity}%, 风速{wind}km/h | {scope_note}"
                )
            },
        )

    async def execute(self, city: str, date: str = "") -> ToolResult:
        city = (city or "").strip()
        if not city:
            # 空城市曾让 wttr.in 按 IP 定位并返回不可信数据（2026-12-24 实测）
            return ToolResult(
                success=False,
                error="city 不能为空：请先向用户确认要查哪个城市（不要用空城市直接查询）",
            )
        # 网络类异常默认重试一次；错误文案永远带异常类型，不再出现 `error=""`
        # （2026-12-23 实机探查：上海天气 httpx 异常 str(exc) 为空，日志与回答都无从诊断）
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            try:
                return await self._fetch(city, date)
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt == 0:
                    self.logger.warning(
                        self.name, f"网络异常，重试一次: {type(exc).__name__}: {exc}"
                    )
                    continue
                break
            except Exception as exc:
                last_exc = exc
                break

        assert last_exc is not None
        kind = "网络超时" if isinstance(last_exc, httpx.TimeoutException) else "请求失败"
        detail = str(last_exc).strip()
        msg = f"{type(last_exc).__name__}: {detail}" if detail else type(last_exc).__name__
        self.logger.error(self.name, f"{kind}: {msg}")
        return ToolResult(success=False, error=f"{kind}: {msg}")

    def _to_lookup_name(self, city: str) -> str:
        mapping = {
            "北京": "Beijing",
            "上海": "Shanghai",
            "广州": "Guangzhou",
            "深圳": "Shenzhen",
            "杭州": "Hangzhou",
            "成都": "Chengdu",
            "武汉": "Wuhan",
            "西安": "Xian",
            "重庆": "Chongqing",
            "厦门": "Xiamen",
            "南京": "Nanjing",
            "天津": "Tianjin",
            "苏州": "Suzhou",
            "青岛": "Qingdao",
            "长沙": "Changsha",
            "大连": "Dalian",
            "沈阳": "Shenyang",
            "郑州": "Zhengzhou",
        }
        return mapping.get(city, city)
