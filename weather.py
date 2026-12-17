"""D200 홈의 현재 날씨. Weather data by Open-Meteo (https://open-meteo.com/)."""

from __future__ import annotations

import io
import json
import ssl
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from urllib.request import urlopen

import certifi
from PIL import Image, ImageDraw

from clock import H, W, _kr, _sf, render_message
from i18n import t

KST = timezone(timedelta(hours=9))


@dataclass(frozen=True)
class Conditions:
    time: datetime
    temperature: float
    feels_like: float
    humidity: int
    code: int
    daytime: bool


def fetch(location: dict) -> Conditions:
    query = urlencode({
        "latitude": location["latitude"],
        "longitude": location["longitude"],
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,is_day",
        "timeformat": "unixtime",
    })
    with urlopen("https://api.open-meteo.com/v1/forecast?" + query, timeout=8,
                 context=ssl.create_default_context(cafile=certifi.where())) as response:
        data = json.load(response)["current"]
    return Conditions(datetime.fromtimestamp(data["time"], KST), float(data["temperature_2m"]),
                      float(data["apparent_temperature"]), int(data["relative_humidity_2m"]),
                      int(data["weather_code"]), bool(data["is_day"]))


def description(code: int) -> str:
    if code in (0, 1):
        return t("맑음", "Clear")
    if code == 2:
        return t("구름 조금", "Partly cloudy")
    if code == 3:
        return t("흐림", "Overcast")
    if code in (45, 48):
        return t("안개", "Fog")
    if code in (51, 53, 55, 56, 57):
        return t("이슬비", "Drizzle")
    if code in (61, 63, 65, 66, 67):
        return t("비", "Rain")
    if code in (71, 73, 75, 77, 85, 86):
        return t("눈", "Snow")
    if code in (80, 81, 82):
        return t("소나기", "Showers")
    if code in (95, 96, 99):
        return t("뇌우", "Storm")
    return "—"


def render(name: str, current: Conditions | None, failed: bool) -> bytes:
    if current is None or datetime.now(KST) - current.time > timedelta(hours=1):
        message = t("날씨 불러오는 중", "Loading weather") if not failed and not current else t("날씨 갱신 지연", "Weather unavailable")
        return render_message(name, [message, t("눌러서 다시 조회", "Tap to retry")], "#7dcfff")

    bg = "#112138" if current.daytime else "#141a30"
    img = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)
    draw.text((22, 27), name, font=_kr(28, 6), fill="#8cdcff", anchor="lm")
    stamp = current.time.strftime("%H:%M")
    stamp += t(" 이전 값", " cached") if failed else t(" 기준", " KST")
    draw.text((W - 20, 27), stamp, font=_kr(21, 4), fill="#ffb777" if failed else "#afc5e3", anchor="rm")

    # 해·달과 구름은 작은 화면에서도 글꼴에 관계없이 표시한다.
    if current.code <= 2:
        draw.ellipse((245, 59, 296, 110), fill="#ffd580" if current.daytime else "#fff1b8")
        if not current.daytime:
            draw.ellipse((262, 51, 302, 92), fill=bg)
    if current.code >= 2:
        draw.ellipse((250, 83, 282, 115), fill="#c2d8f5")
        draw.ellipse((263, 72, 303, 112), fill="#c2d8f5")
        draw.rounded_rectangle((250, 90, 314, 115), 13, fill="#c2d8f5")
        if current.code >= 51:
            for x in (262, 282, 302):
                if current.code in (71, 73, 75, 77, 85, 86):
                    draw.ellipse((x - 3, 121, x + 3, 127), fill="white")
                else:
                    draw.line((x, 120, x - 4, 128), fill="#73c5ff", width=4)

    temp = f"{current.temperature:.1f}°C"
    draw.text((18, 88), temp, font=_sf(66 if len(temp) < 7 else 58), fill="#f4f8ff", anchor="lm")
    label = description(current.code)
    draw.text((381, 91), label, font=_kr(25 if len(label) <= 5 else 18, 6), fill="#e3efff", anchor="mm")
    draw.line((20, 140, W - 20, 140), fill="#344461", width=2)
    draw.text((20, 166), t("체감 ", "Feels ") + f"{current.feels_like:.1f}°", font=_kr(23, 4), fill="#dfeaff", anchor="lm")
    draw.text((174, 166), t("습도 ", "RH ") + f"{current.humidity}%", font=_kr(23, 4), fill="#dfeaff", anchor="lm")
    draw.text((W - 18, 166), "Open-Meteo", font=_sf(17), fill="#a1b5ce", anchor="rm")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
