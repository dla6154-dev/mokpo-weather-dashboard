from __future__ import annotations

import asyncio
from collections import Counter
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta

KST = timezone(timedelta(hours=9))
WRN_SERVICE_KEY = "4063f2c2047eaf451ca47bba11369c953e228d145a62d2be87ad7af1d0f3960f"  # 공공데이터포털 기상특보 조회서비스
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .clients import WeatherApiClient
from .config import AppSettings, load_settings
from .models import Query1ColumnSizePreference, Query1Row, Query1SelectionPreference
from .parsers import degrees_to_compass, normalize_query1_numeric, parse_query1_rows
from .service import AreaWarningBuilder, AreaWarningService, DashboardService, Query1Service
from .tide_service import TideService

QUERY1_COLUMN_DEFS = [
    {"key": "hhmm", "label": "시간"},
    {"key": "observationType", "label": "구분"},
    {"key": "stationName", "label": "관측소"},
    {"key": "windDirection", "label": "풍향"},
    {"key": "windSpeed", "label": "풍속"},
    {"key": "gust", "label": "돌풍"},
    {"key": "waveHeight", "label": "유의파고"},
    {"key": "waveHeightMax", "label": "최대파고"},
]
QUERY1_COLUMN_SIZE_DEFAULTS = {column["key"]: 13 for column in QUERY1_COLUMN_DEFS}
QUERY1_COLUMN_SIZE_MIN = 10
QUERY1_COLUMN_SIZE_MAX = 32
SHIPINFO_FIXED_AREA_SELECTION_KEYS = [
    "22A30105",  # 3. 전남남부서해앞바다
    "12A30212",  # 5. 서해남부남쪽안쪽먼바다
    "12B10201",  # 7. 남해서부서쪽먼바다
    "12B10302",  # 8. 제주도북부앞바다
    "12B10100",  # 6. 남해서부앞바다
]
SHIPINFO_FIXED_QUERY1_SELECTION_KEYS = [
    "C:파고BUOY|22500|조도",      # 11
    "C:파고BUOY|22449|진도",      # 13
    "L:등표|959|해수서",          # 15
    "C:파고BUOY|22481|맹골수도",   # 16
    "B:BUOY|22297|가거도",        # 17
    "B:BUOY|22184|추자도",        # 18
    "C:파고BUOY|22457|제주항",     # 21
    "N:조위관측소|690704|제주",    # 22
    "등대/등표|1139001|하조도등대",  # 25
]


def _mask_auth_key(url: str, auth_key: str) -> str:
    if not auth_key:
        return url
    return url.replace(auth_key, "****")


def _parse_buoy_station_info(text: str) -> dict[str, dict[str, str]]:
    stations: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) < 9:
            continue
        station_id = parts[0].strip()
        stations[station_id] = {
            "station_name": parts[6].strip(),
            "station_name_en": parts[7].strip(),
            "forecast_id": parts[8].strip(),
        }
    return stations


def _query1_row_to_compare_dict(row: Query1Row, source: str) -> dict[str, str]:
    return {
        "station_id": row.station_id,
        "observation_type": row.observation_type,
        "station_name": row.station_name,
        "observed_at": f"{row.year}{row.month_day}{row.hhmm}",
        "observed_hhmm": row.hhmm,
        "wind_direction": row.wind_direction,
        "wind_speed": row.wind_speed,
        "gust": row.gust,
        "wave_height": row.wave_height,
        "wave_height_max": row.wave_height_max,
        "source": source,
    }


def _parse_compact_tm(value: str | None, timezone_name: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.strptime(text, "%Y%m%d%H%M")
    except ValueError:
        return None
    return parsed.replace(tzinfo=ZoneInfo(timezone_name))


def _normalize_query1_column_sizes(data: dict | None) -> dict[str, int]:
    normalized: dict[str, int] = {}
    for key, default in QUERY1_COLUMN_SIZE_DEFAULTS.items():
        try:
            raw_value = data.get(key, default) if isinstance(data, dict) else default
            value = int(float(raw_value))
        except (TypeError, ValueError):
            value = default
        normalized[key] = max(QUERY1_COLUMN_SIZE_MIN, min(QUERY1_COLUMN_SIZE_MAX, value))
    return normalized


def _format_compact_timestamp(value: str | None) -> str:
    text = str(value or "").strip()
    if len(text) != 12 or not text.isdigit():
        return text
    return f"{text[4:6]}/{text[6:8]} {text[8:10]}:{text[10:12]}"


def _format_hhmm(value: str | None) -> str:
    text = str(value or "").strip()
    if len(text) == 4 and text.isdigit():
        return f"{text[:2]}:{text[2:]}"
    return text or "-"


def _query1_selection_key(row: Query1Row) -> str:
    return f"{row.observation_type}|{row.station_id}|{row.station_name}"


def _observation_type_label(value: str) -> str:
    text = str(value or "").strip()
    return text.split(":", 1)[1] if ":" in text else text


def _has_metric_value(value: str | None) -> bool:
    text = str(value or "").strip()
    return text not in {"", "-"}


def _build_shipinfo_weather_metrics(row: Query1Row) -> list[dict[str, str]]:
    type_label = _observation_type_label(row.observation_type)

    if type_label == "파고BUOY":
        return (
            [{"label": "파고", "value": row.wave_height.strip()}]
            if _has_metric_value(row.wave_height)
            else []
        )

    metrics: list[dict[str, str]] = []

    if _has_metric_value(row.wind_direction):
        metrics.append({"label": "풍향", "value": row.wind_direction.strip()})
    if _has_metric_value(row.wind_speed):
        metrics.append({"label": "풍속", "value": row.wind_speed.strip()})

    if type_label in {"BUOY", "조위관측소", "연안방재", "기상1호"} and _has_metric_value(row.gust):
        metrics.append({"label": "돌풍", "value": row.gust.strip()})

    if type_label == "BUOY":
        if _has_metric_value(row.wave_height):
            metrics.append({"label": "파고", "value": row.wave_height.strip()})
        if _has_metric_value(row.wave_height_max):
            metrics.append({"label": "최대파고", "value": row.wave_height_max.strip()})

    if type_label in {"등표", "등대/등표"} and _has_metric_value(row.visibility):
        metrics.append({"label": "가시거리", "value": row.visibility.strip()})

    return metrics


def _split_shipinfo_weather_metrics(
    metrics: list[dict[str, str]]
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    wind_labels = {"풍향", "풍속", "돌풍"}
    wind_metrics = [metric for metric in metrics if metric["label"] in wind_labels]
    detail_metrics = [metric for metric in metrics if metric["label"] not in wind_labels]
    return wind_metrics, detail_metrics


def _warning_tone(level: str) -> str:
    if "경보" in level:
        return "danger"
    if "주의" in level:
        return "warning"
    if "예비" in level:
        return "info"
    return "normal"


def _build_shipinfo_warning_cards(snapshot) -> list[dict]:
    entry_map = {entry.selection_key: entry for entry in snapshot.entries}
    cards: list[dict] = []
    for selection_key in SHIPINFO_FIXED_AREA_SELECTION_KEYS:
        entry = entry_map.get(selection_key)
        if entry is None:
            continue
        warnings = [
            {
                "title": f"{warning.warning_type}{warning.level}",
                "command": warning.command,
                "effective_at": _format_compact_timestamp(warning.effective_at),
                "issued_at": _format_compact_timestamp(warning.issued_at),
                "tone": _warning_tone(warning.level),
            }
            for warning in entry.warnings
        ]
        cards.append(
            {
                "area_label": entry.area_label,
                "has_warning": bool(warnings),
                "status_text": warnings[0]["title"] if warnings else "특보 없음",
                "warnings": warnings,
            }
        )
    return cards


def _build_shipinfo_weather_cards(snapshot) -> list[dict]:
    row_map = {_query1_selection_key(row): row for row in snapshot.rows}
    cards: list[dict] = []
    for selection_key in SHIPINFO_FIXED_QUERY1_SELECTION_KEYS:
        row = row_map.get(selection_key)
        if row is None:
            continue
        metrics = _build_shipinfo_weather_metrics(row)
        wind_metrics, detail_metrics = _split_shipinfo_weather_metrics(metrics)
        cards.append(
            {
                "station_name": row.station_name,
                "type_label": _observation_type_label(row.observation_type),
                "observed_at": _format_hhmm(row.hhmm),
                "wind_metrics": wind_metrics,
                "detail_metrics": detail_metrics,
            }
        )
    return cards


def _load_query1_column_sizes(settings: AppSettings) -> dict[str, int]:
    path = settings.query1_column_sizes_path
    if path.exists():
        try:
            return _normalize_query1_column_sizes(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            pass
    return dict(QUERY1_COLUMN_SIZE_DEFAULTS)


def _build_kma_buoy_compare_context(
    client: WeatherApiClient,
    query1_rows: list[Query1Row],
    tm: str | None = None,
) -> dict:
    current = client.now()
    request_tm = tm or current.strftime("%Y%m%d%H%M")
    request_url = client.build_kma_buoy_url(tm=request_tm)
    sea_obs_text = client.fetch_sea_obs()
    text = client.fetch_kma_buoy_at(request_tm)
    query1_station_lookup: dict[str, dict[str, str]] = {}
    for row in query1_rows:
        station_id = row.station_id.strip()
        if not station_id or station_id in query1_station_lookup:
            continue
        query1_station_lookup[station_id] = {
            "observation_type": row.observation_type,
            "station_name": row.station_name,
        }
    buoy_station_info = _parse_buoy_station_info(client.fetch_station_info("BUOY"))
    sea_obs_rows = [
        _query1_row_to_compare_dict(row, "sea_obs.php")
        for row in parse_query1_rows(sea_obs_text, "")
    ]

    raw_rows: list[dict[str, str]] = []
    latest_by_stn: dict[str, dict[str, str]] = {}
    raw_time_counter: Counter[str] = Counter()

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) < 15:
            continue
        observed_at = parts[0].strip()
        station_id = parts[1].strip()
        entry = {
            "observed_at": observed_at,
            "observed_hhmm": observed_at[8:12] if len(observed_at) >= 12 else observed_at,
            "station_id": station_id,
            "wind_direction": degrees_to_compass(parts[2]),
            "wind_speed": normalize_query1_numeric(parts[3]),
            "gust": normalize_query1_numeric(parts[4]),
            "wave_height_max": normalize_query1_numeric(parts[12], invalid_high=999),
            "wave_height": normalize_query1_numeric(parts[13]),
            "source": "kma_buoy.php",
        }
        raw_rows.append(entry)
        raw_time_counter[entry["observed_hhmm"]] += 1
        existing = latest_by_stn.get(station_id)
        if existing is None or entry["observed_at"] > existing["observed_at"]:
            latest_by_stn[station_id] = entry

    latest_rows = sorted(
        latest_by_stn.values(),
        key=lambda item: (item["observed_at"], item["station_id"]),
        reverse=True,
    )
    for row in latest_rows:
        mapping = query1_station_lookup.get(row["station_id"], {})
        fallback_mapping = buoy_station_info.get(row["station_id"], {})
        row["observation_type"] = mapping.get("observation_type", "B:BUOY")
        row["station_name"] = mapping.get("station_name") or fallback_mapping.get("station_name", "-")
    latest_time_counter = Counter(item["observed_hhmm"] for item in latest_rows)
    latest_hhmm = latest_rows[0]["observed_hhmm"] if latest_rows else ""

    time_distribution = [
        {"hhmm": hhmm, "raw_count": raw_time_counter[hhmm], "latest_count": latest_time_counter.get(hhmm, 0)}
        for hhmm, _ in sorted(raw_time_counter.items(), reverse=True)
    ]
    lagging_rows = [item for item in latest_rows if item["observed_hhmm"] != latest_hhmm]

    kma_latest_by_stn = {row["station_id"]: row for row in latest_rows}
    combined_rows: list[dict[str, str]] = []
    duplicate_station_ids: list[str] = []
    seen_station_ids: set[str] = set()

    for sea_row in sea_obs_rows:
        station_id = sea_row["station_id"]
        replacement = kma_latest_by_stn.get(station_id)
        if replacement:
            combined_rows.append(replacement)
            duplicate_station_ids.append(station_id)
        else:
            combined_rows.append(sea_row)
        seen_station_ids.add(station_id)

    for station_id, row in kma_latest_by_stn.items():
        if station_id not in seen_station_ids:
            combined_rows.append(row)

    combined_rows.sort(
        key=lambda item: (
            item.get("observation_type", ""),
            item.get("station_name", ""),
            item.get("station_id", ""),
        )
    )

    combined_source_counter = Counter(row["source"] for row in combined_rows)
    sea_obs_latest_hhmm = max((row["observed_hhmm"] for row in sea_obs_rows), default="")

    python_code = "\n".join(
        [
            "tm = now.strftime('%Y%m%d%H%M')",
            "kma_text = client.fetch_kma_buoy_at(tm)",
            "sea_text = client.fetch_sea_obs()",
            "",
            "latest_by_stn = {}",
            "for line in kma_text.splitlines():",
            "    parts = line.split()",
            "    if len(parts) < 15 or line.startswith('#'):",
            "        continue",
            "    observed_at = parts[0]",
            "    stn = parts[1]",
            "    row = parts",
            "    if stn not in latest_by_stn or observed_at > latest_by_stn[stn][0]:",
            "        latest_by_stn[stn] = (observed_at, row)",
            "",
            "sea_rows = parse_query1_rows(sea_text, '')",
            "final_rows = []",
            "for row in sea_rows:",
            "    if row.station_id in latest_by_stn:",
            "        final_rows.append(latest_by_stn[row.station_id][1])",
            "    else:",
            "        final_rows.append(row)",
        ]
    )

    return {
        "requested_at": current.strftime("%Y-%m-%d %H:%M:%S"),
        "request_tm": request_tm,
        "request_url": _mask_auth_key(request_url, client.settings.kma_pub_auth_key),
        "sea_obs_latest_hhmm": sea_obs_latest_hhmm,
        "sea_obs_row_count": len(sea_obs_rows),
        "raw_row_count": len(raw_rows),
        "unique_station_count": len(latest_rows),
        "latest_row_count": len(latest_rows),
        "latest_hhmm": latest_hhmm,
        "time_distribution": time_distribution,
        "latest_rows": latest_rows,
        "lagging_rows": lagging_rows[:12],
        "combined_rows": combined_rows,
        "duplicate_station_count": len(set(duplicate_station_ids)),
        "combined_row_count": len(combined_rows),
        "combined_kma_count": combined_source_counter.get("kma_buoy.php", 0),
        "combined_sea_count": combined_source_counter.get("sea_obs.php", 0),
        "python_code": python_code,
    }


def create_app(
    service: DashboardService | None = None,
    query1_service: Query1Service | None = None,
    area_warning_service: AreaWarningService | None = None,
    tide_service: TideService | None = None,
    settings: AppSettings | None = None,
) -> FastAPI:
    app_settings = settings or load_settings()
    shared_client = WeatherApiClient(app_settings)
    dashboard_service = service or DashboardService(app_settings, shared_client)
    query1_snapshot_service = query1_service or Query1Service(app_settings, shared_client)
    area_warning_snapshot_service = area_warning_service or AreaWarningService(app_settings, shared_client)
    tide_snapshot_service = tide_service or TideService(app_settings, shared_client)
    query1_column_sizes = _load_query1_column_sizes(app_settings)
    templates = Jinja2Templates(directory=str(app_settings.template_dir))

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await dashboard_service.start()
        await query1_snapshot_service.start()
        await area_warning_snapshot_service.start()
        await tide_snapshot_service.start()
        try:
            yield
        finally:
            await tide_snapshot_service.stop()
            await area_warning_snapshot_service.stop()
            await query1_snapshot_service.stop()
            await dashboard_service.stop()

    app = FastAPI(title="목포 기상상황부 대시보드", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "https://shipinfo-system.netlify.app",
            "https://dla6154-dev.github.io",
            "https://dla6154-dev.github.io/ferry-dashboard",
            "https://vessel-inspection-app.pages.dev",
            "http://127.0.0.1:8000",
            "http://127.0.0.1:8768",
            "http://localhost:8000",
            "http://localhost:8768",
        ],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.mount("/static", StaticFiles(directory=str(app_settings.static_dir)), name="static")

    def is_embed(request: Request) -> bool:
        return request.query_params.get("embed", "").lower() in {"1", "true", "yes"}

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        snapshot = dashboard_service.get_snapshot()
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "snapshot_json": json.dumps(snapshot.model_dump(mode="json", by_alias=True), ensure_ascii=False),
                "client_refresh_seconds": app_settings.client_refresh_interval_seconds,
                "embed": is_embed(request),
            },
        )

    @app.get("/query1", response_class=HTMLResponse)
    async def query1_page(request: Request) -> HTMLResponse:
        preview_tm = request.query_params.get("tm")
        if preview_tm:
            preview_now = _parse_compact_tm(preview_tm, app_settings.timezone_name) or shared_client.now()
            snapshot = await asyncio.to_thread(
                query1_snapshot_service.builder.build,
                preview_now,
                preview_tm,
            )
            snapshot_data = snapshot.snapshot
        else:
            snapshot_data = query1_snapshot_service.get_snapshot()
        return templates.TemplateResponse(
            request,
            "query1.html",
            {
                "snapshot_json": json.dumps(snapshot_data.model_dump(mode="json", by_alias=True), ensure_ascii=False),
                "client_refresh_seconds": app_settings.runtime_config.get("query1_refresh_seconds"),
                "default_selection_json": json.dumps(app_settings.query1_default_selection, ensure_ascii=False),
                "column_sizes_json": json.dumps(query1_column_sizes, ensure_ascii=False),
                "embed": is_embed(request),
                "preview_tm": preview_tm or "",
            },
        )

    @app.get("/query1-columns", response_class=HTMLResponse)
    async def query1_column_page(request: Request) -> HTMLResponse:
        snapshot_data = query1_snapshot_service.get_snapshot()
        return templates.TemplateResponse(
            request,
            "query1_columns.html",
            {
                "snapshot_json": json.dumps(snapshot_data.model_dump(mode="json", by_alias=True), ensure_ascii=False),
                "column_sizes_json": json.dumps(query1_column_sizes, ensure_ascii=False),
                "column_defs_json": json.dumps(QUERY1_COLUMN_DEFS, ensure_ascii=False),
            },
        )

    @app.get("/area-warnings", response_class=HTMLResponse)
    async def area_warning_page(request: Request) -> HTMLResponse:
        preview_tm = request.query_params.get("tm")
        if preview_tm:
            preview_now = _parse_compact_tm(preview_tm, app_settings.timezone_name) or shared_client.now()
            snapshot = await asyncio.to_thread(
                AreaWarningBuilder(app_settings, shared_client).build,
                preview_now,
                preview_tm,
            )
            snapshot_data = snapshot.snapshot
            default_selection = [
                entry.selection_key for entry in snapshot_data.entries if entry.warnings
            ] or app_settings.area_warning_default_selection
        else:
            snapshot_data = area_warning_snapshot_service.get_snapshot()
            default_selection = app_settings.area_warning_default_selection
        return templates.TemplateResponse(
            request,
            "area_warnings.html",
            {
                "snapshot_json": json.dumps(snapshot_data.model_dump(mode="json", by_alias=True), ensure_ascii=False),
                "client_refresh_seconds": app_settings.client_refresh_interval_seconds,
                "default_selection_json": json.dumps(default_selection, ensure_ascii=False),
                "embed": is_embed(request),
                "preview_tm": preview_tm or "",
            },
        )

    @app.get("/tides", response_class=HTMLResponse)
    async def tides_page(request: Request) -> HTMLResponse:
        snapshot = tide_snapshot_service.get_snapshot()
        return templates.TemplateResponse(
            request,
            "tides.html",
            {
                "snapshot_json": json.dumps(snapshot.model_dump(mode="json", by_alias=True), ensure_ascii=False),
                "client_refresh_seconds": app_settings.client_refresh_interval_seconds,
                "embed": is_embed(request),
            },
        )

    @app.get("/tide-size-preview", response_class=HTMLResponse)
    async def tide_size_preview_page(request: Request) -> HTMLResponse:
        snapshot = tide_snapshot_service.get_snapshot()
        return templates.TemplateResponse(
            request,
            "tide_size_preview.html",
            {
                "snapshot_json": json.dumps(snapshot.model_dump(mode="json", by_alias=True), ensure_ascii=False),
            },
        )

    @app.get("/tide-layout-preview", response_class=HTMLResponse)
    async def tide_layout_preview_page(request: Request) -> HTMLResponse:
        snapshot = tide_snapshot_service.get_snapshot()
        return templates.TemplateResponse(
            request,
            "tide_layout_preview.html",
            {
                "snapshot_json": json.dumps(snapshot.model_dump(mode="json", by_alias=True), ensure_ascii=False),
                "client_refresh_seconds": app_settings.client_refresh_interval_seconds,
            },
        )

    @app.get("/tide-table-preview", response_class=HTMLResponse)
    async def tide_table_preview_page(request: Request) -> HTMLResponse:
        snapshot = tide_snapshot_service.get_snapshot()
        return templates.TemplateResponse(
            request,
            "tide_table_preview.html",
            {
                "snapshot_json": json.dumps(snapshot.model_dump(mode="json", by_alias=True), ensure_ascii=False),
                "client_refresh_seconds": app_settings.client_refresh_interval_seconds,
            },
        )

    def _load_overview_layout() -> dict:
        path = app_settings.overview_layout_path
        if not path.exists():
            return {"leftPct": 40, "topHeightPx": 248, "rightZoom": 1.0, "leftZoom": 1.0, "bottomZoom": 1.0}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {"leftPct": 40, "topHeightPx": 248, "rightZoom": 1.0, "leftZoom": 1.0, "bottomZoom": 1.0}

    @app.get("/overview", response_class=HTMLResponse)
    async def overview_page(request: Request) -> HTMLResponse:
        raise HTTPException(status_code=410, detail="This page has been removed.")

    @app.get("/shipinfo-summary", response_class=HTMLResponse)
    async def shipinfo_summary_page(request: Request) -> HTMLResponse:
        area_snapshot = area_warning_snapshot_service.get_snapshot()
        query1_snapshot = query1_snapshot_service.get_snapshot()
        return templates.TemplateResponse(
            request,
            "shipinfo_summary.html",
            {
                "warning_cards": _build_shipinfo_warning_cards(area_snapshot),
                "weather_cards": _build_shipinfo_weather_cards(query1_snapshot),
                "area_generated_at": area_snapshot.meta.generated_at.strftime("%Y-%m-%d %H:%M") if area_snapshot.meta.generated_at else "-",
                "query_generated_at": query1_snapshot.meta.generated_at.strftime("%Y-%m-%d %H:%M") if query1_snapshot.meta.generated_at else "-",
                "refresh_ms": max(15000, app_settings.client_refresh_interval_seconds * 1000),
            },
        )

    @app.get("/kma-buoy-compare", response_class=HTMLResponse)
    async def kma_buoy_compare_page(request: Request) -> HTMLResponse:
        query1_snapshot = query1_snapshot_service.get_snapshot()
        return templates.TemplateResponse(
            request,
            "kma_buoy_compare.html",
            _build_kma_buoy_compare_context(
                shared_client,
                query1_snapshot.rows,
                request.query_params.get("tm"),
            ),
        )

    @app.get("/api/overview/layout")
    async def get_overview_layout():
        return _load_overview_layout()

    @app.put("/api/overview/layout")
    async def save_overview_layout(request: Request):
        data = await request.json()
        layout = {
            "leftPct": float(data.get("leftPct", 40)),
            "topHeightPx": float(data.get("topHeightPx", 248)),
            "rightZoom": float(data.get("rightZoom", 1.0)),
            "leftZoom": float(data.get("leftZoom", 1.0)),
            "bottomZoom": float(data.get("bottomZoom", 1.0)),
        }
        app_settings.overview_layout_path.write_text(
            json.dumps(layout, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return layout

    @app.get("/api/dashboard/snapshot")
    async def get_snapshot():
        return dashboard_service.get_snapshot()

    @app.get("/api/dashboard/warning-map.png")
    async def get_dashboard_warning_map():
        path = dashboard_service.get_warning_map_path()
        if path is None:
            raise HTTPException(status_code=404, detail="Warning map cache is empty.")
        return FileResponse(path, media_type="image/png")

    @app.get("/api/health")
    async def get_health():
        return dashboard_service.get_health()

    @app.get("/api/query1/snapshot")
    async def get_query1_snapshot(request: Request):
        preview_tm = request.query_params.get("tm")
        if preview_tm:
            preview_now = _parse_compact_tm(preview_tm, app_settings.timezone_name) or shared_client.now()
            result = await asyncio.to_thread(
                query1_snapshot_service.builder.build,
                preview_now,
                preview_tm,
            )
            return result.snapshot
        return query1_snapshot_service.get_snapshot()

    @app.get("/api/query1/health")
    async def get_query1_health():
        return query1_snapshot_service.get_health()

    @app.get("/api/query1/log-summary")
    async def get_query1_log_summary():
        return query1_snapshot_service.get_log_summary()

    @app.put("/api/query1/preferences")
    async def save_query1_preferences(preference: Query1SelectionPreference):
        selected_keys = list(dict.fromkeys(preference.selected_keys))
        app_settings.query1_default_selection_path.write_text(
            json.dumps(selected_keys, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        app_settings.query1_default_selection = selected_keys
        return Query1SelectionPreference(selected_keys=selected_keys)

    @app.get("/api/query1/column-sizes")
    async def get_query1_column_sizes():
        return Query1ColumnSizePreference(column_sizes=query1_column_sizes)

    @app.put("/api/query1/column-sizes")
    async def save_query1_column_sizes(preference: Query1ColumnSizePreference):
        normalized = _normalize_query1_column_sizes(preference.column_sizes)
        app_settings.query1_column_sizes_path.write_text(
            json.dumps(normalized, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        query1_column_sizes.clear()
        query1_column_sizes.update(normalized)
        return Query1ColumnSizePreference(column_sizes=dict(query1_column_sizes))

    @app.get("/api/area-warnings/snapshot")
    async def get_area_warning_snapshot(request: Request):
        preview_tm = request.query_params.get("tm")
        if preview_tm:
            preview_now = _parse_compact_tm(preview_tm, app_settings.timezone_name) or shared_client.now()
            result = await asyncio.to_thread(
                AreaWarningBuilder(app_settings, shared_client).build,
                preview_now,
                preview_tm,
            )
            return result.snapshot
        return area_warning_snapshot_service.get_snapshot()

    @app.get("/api/area-warnings/health")
    async def get_area_warning_health():
        return area_warning_snapshot_service.get_health()

    @app.put("/api/area-warnings/preferences")
    async def save_area_warning_preferences(preference: Query1SelectionPreference):
        selected_keys = list(dict.fromkeys(preference.selected_keys))
        app_settings.area_warning_default_selection_path.write_text(
            json.dumps(selected_keys, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        app_settings.area_warning_default_selection = selected_keys
        return Query1SelectionPreference(selected_keys=selected_keys)

    @app.get("/api/tides/snapshot")
    async def get_tide_snapshot():
        return tide_snapshot_service.get_snapshot()

    @app.get("/api/tides/health")
    async def get_tide_health():
        return tide_snapshot_service.get_health()

    @app.get("/api/tides/monthly")
    async def get_tide_monthly(ym: str = ""):
        now = shared_client.now()
        target_ym = ym.strip() or now.strftime("%Y%m")
        if not target_ym.isdigit() or len(target_ym) != 6:
            raise HTTPException(status_code=400, detail="ym must be YYYYMM (e.g. 202607)")
        if not app_settings.tide_service_key:
            raise HTTPException(status_code=503, detail="TIDE_SERVICE_KEY not configured")
        result = await asyncio.to_thread(tide_snapshot_service.builder.build_monthly, target_ym)
        return result

    @app.get("/api/tides/weekly")
    async def get_tide_weekly(start: str = "", days: int = 7):
        now = shared_client.now()
        target_start = start.strip() or now.strftime("%Y%m%d")
        if not target_start.isdigit() or len(target_start) != 8:
            raise HTTPException(status_code=400, detail="start must be YYYYMMDD")
        try:
            datetime.strptime(target_start, "%Y%m%d")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="start is not a valid date") from exc
        if not 1 <= days <= 7:
            raise HTTPException(status_code=400, detail="days must be between 1 and 7")
        if not app_settings.tide_service_key:
            raise HTTPException(status_code=503, detail="TIDE_SERVICE_KEY not configured")
        return await asyncio.to_thread(
            tide_snapshot_service.builder.build_range,
            target_start,
            days,
        )

    @app.get("/api/sfc/obs")
    async def get_sfc_obs(stn: int = 268):
        """지상관측 현재기상 (온도/풍속/시정) — STN 268 진도군 기본"""
        now = shared_client.now()
        # 정각 단위 (현재 시각의 정각)
        tm = now.strftime("%Y%m%d%H") + "00"
        def _fetch():
            text = shared_client.fetch_sfc_obs(stn, tm)
            for line in text.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split()
                if len(parts) < 33:
                    continue
                try:
                    ws = float(parts[3])   # WS: 풍속 m/s
                    ta = float(parts[11])  # TA: 기온 °C
                    vs = float(parts[32])  # VS: 시정 (10m 단위)
                except (ValueError, IndexError):
                    continue
                ws_int = round(ws)
                wind_range = f"{max(0, ws_int-1)}-{ws_int+1}"
                vis_km = round(vs * 10 / 1000, 1)
                if vis_km >= 10:
                    vis_km = 10
                return {
                    "ok": True, "stn": stn, "tm": tm,
                    "wind_speed": ws, "wind_range": wind_range,
                    "temperature": ta,
                    "visibility_km": vis_km,
                }
            return {"ok": False, "error": "데이터 없음", "stn": stn, "tm": tm}
        return await asyncio.to_thread(_fetch)

    # ── 푸시 알림 ──
    VAPID_PRIVATE_KEY_PEM = """-----BEGIN EC PRIVATE KEY-----
MHcCAQEEIEIkBTKO9q/V/QApMiGBs1b+iyzhbHnURNtERSpS1XKkoAoGCCqGSM49
AwEHoUQDQgAEo+DpShmPO5b/c+AfQUEtFKhT4oex4ZpdP2jhCAC2kzUmWGYcSZyc
+t80Bhvjmso6+OH7qD9f/+SiaGKq7tgJsg==
-----END EC PRIVATE KEY-----"""
    VAPID_PUBLIC_KEY = "BKPg6UoZjzuW_3PgH0FBLRSoU-KHseGaXT9o4QgAtpM1JlhmHEmcnPrfNAYb45rKOvjh-6g_X__komhiqu7YCbI"
    VAPID_CLAIMS = {"sub": "mailto:dla6154@gmail.com"}
    SUPABASE_URL = "https://fnpsaypaxpxyyqmrqwai.supabase.co"
    SUPABASE_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6ImZucHNheXBheHB4eXlxbXJxd2FpIiwicm9sZSI6ImFub24iLCJpYXQiOjE3NzM5OTc1NzYsImV4cCI6MjA4OTU3MzU3Nn0.yZir2n-zxnbedVdIKwpqJAnWjuwEp96jIYjOY6cNPe4"

    def _supabase_headers():
        return {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}", "Content-Type": "application/json"}

    async def _sb_get(path: str):
        import httpx
        async with httpx.AsyncClient() as c:
            r = await c.get(f"{SUPABASE_URL}/rest/v1/{path}", headers=_supabase_headers(), timeout=10)
            return r.json()

    async def _sb_post(path: str, data: dict):
        import httpx
        async with httpx.AsyncClient() as c:
            r = await c.post(f"{SUPABASE_URL}/rest/v1/{path}", headers={**_supabase_headers(), "Prefer": "return=minimal"}, json=data, timeout=10)
            return r.status_code

    async def _sb_upsert(path: str, data: dict, on_conflict: str = ""):
        import httpx
        h = {**_supabase_headers(), "Prefer": f"resolution=merge-duplicates,return=minimal"}
        if on_conflict:
            h["Prefer"] += f",on_conflict={on_conflict}"
        async with httpx.AsyncClient() as c:
            r = await c.post(f"{SUPABASE_URL}/rest/v1/{path}?on_conflict={on_conflict}", headers=h, json=data, timeout=10)
            return r.status_code

    async def _sb_delete(path: str):
        import httpx
        async with httpx.AsyncClient() as c:
            r = await c.delete(f"{SUPABASE_URL}/rest/v1/{path}", headers=_supabase_headers(), timeout=10)
            return r.status_code

    def _get_vapid_private_key_b64():
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
        import base64
        key = load_pem_private_key(VAPID_PRIVATE_KEY_PEM.strip().encode(), password=None)
        raw = key.private_numbers().private_value.to_bytes(32, "big")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    def _send_push(subscription_info: dict, title: str, body: str, tag: str = "warning"):
        from pywebpush import webpush, WebPushException
        import json as _json
        try:
            webpush(
                subscription_info=subscription_info,
                data=_json.dumps({"title": title, "body": body, "tag": tag, "url": "https://dla6154-dev.github.io/shipinfo-system/"}),
                vapid_private_key=_get_vapid_private_key_b64(),
                vapid_claims=dict(VAPID_CLAIMS),
            )
            return True
        except Exception as e:
            print(f"Push 실패: {e}")
            return False

    @app.post("/api/push/subscribe")
    async def push_subscribe(request: Request):
        from .push_zones import clean_zones
        sub = await request.json()
        row = {
            "endpoint": sub.get("endpoint"),
            "p256dh": sub.get("keys", {}).get("p256dh"),
            "auth": sub.get("keys", {}).get("auth"),
        }
        if "zones" in sub:  # 예전 앱은 보내지 않음 → 저장된 구역을 건드리지 않는다
            row["zones"] = clean_zones(sub["zones"])
        status = await _sb_upsert("push_subscriptions", row, on_conflict="endpoint")
        return {"ok": status < 300}

    @app.post("/api/push/unsubscribe")
    async def push_unsubscribe(request: Request):
        data = await request.json()
        endpoint = data.get("endpoint", "")
        if endpoint:
            await _sb_delete(f"push_subscriptions?endpoint=eq.{endpoint}")
        return {"ok": True}

    @app.get("/api/push/test-send")
    async def push_test_send():
        """테스트용: 모든 구독자에게 즉시 테스트 알림 발송"""
        try:
            rows = await _sb_get("push_subscriptions?select=endpoint,p256dh,auth")
            if not isinstance(rows, list):
                return {"ok": False, "error": f"Supabase 응답 오류: {rows}"}
            from pywebpush import webpush
            import json as _json
            results = []
            for row in rows:
                sub = {"endpoint": row["endpoint"], "keys": {"p256dh": row["p256dh"], "auth": row["auth"]}}
                try:
                    resp = webpush(
                        subscription_info=sub,
                        data=_json.dumps({"title": "[진도 운항관리] 테스트 알림", "body": "알림이 정상적으로 수신되었습니다.", "tag": "test-notification"}),
                        vapid_private_key=_get_vapid_private_key_b64(),
                        vapid_claims=dict(VAPID_CLAIMS),
                    )
                    results.append({"endpoint": row["endpoint"][:60], "status": getattr(resp, "status_code", None)})
                except Exception as e:
                    results.append({"endpoint": row["endpoint"][:60], "error": str(e)[:300]})
            return {"ok": True, "total": len(rows), "results": results}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    _tide_prefill_state = {"last": 0.0}

    async def _prefill_tide_months():
        import httpx
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone(timedelta(hours=9)))
        nxt = (now.replace(day=1) + timedelta(days=32)).replace(day=1)
        for ym in (now.strftime("%Y%m"), nxt.strftime("%Y%m")):
            try:
                async with httpx.AsyncClient() as c:
                    await c.get(f"{SUPABASE_URL}/functions/v1/fetch-kma-tide-monthly?ym={ym}", headers=_supabase_headers(), timeout=70)
            except Exception as e:
                print(f"조석 미리저장 실패 {ym}: {e}")

    async def _notify_new_wind_scenario():
        import httpx
        rows = await _sb_get("kma_wind_scenario?notified_at=is.null&select=id,issued_at,office&order=id.desc&limit=1")
        if not isinstance(rows, list) or not rows:
            return {"scenario": "none"}
        sc = rows[0]
        from datetime import datetime as _dt, timezone as _tz
        # 먼저 표시를 남긴 쪽만 발송 (동시 호출 시 중복 방지)
        async with httpx.AsyncClient() as c:
            r = await c.patch(
                f"{SUPABASE_URL}/rest/v1/kma_wind_scenario?notified_at=is.null&id=lte.{sc['id']}",
                headers={**_supabase_headers(), "Prefer": "return=representation"},
                json={"notified_at": _dt.now(_tz.utc).isoformat()},
                timeout=10,
            )
        if r.status_code >= 300 or not any(x.get("id") == sc["id"] for x in (r.json() or [])):
            return {"scenario": "skipped"}
        title = "[진도 운항관리] 새로운 기상청 시나리오가 업로드되었습니다"
        body = f"{sc.get('office') or '기상청'} {sc.get('issued_at', '')} 발표\n앱 날씨 화면 > 기상청 시나리오에서 확인하세요."
        subs = await _sb_get("push_subscriptions?select=endpoint,p256dh,auth")
        sent = 0
        for s in subs:
            ok = await asyncio.to_thread(_send_push, {"endpoint": s["endpoint"], "keys": {"p256dh": s["p256dh"], "auth": s["auth"]}}, title, body, "kma-scenario")
            if ok:
                sent += 1
        return {"scenario": sc["id"], "sent": sent}

    @app.get("/api/push/scenario-check")
    async def push_scenario_check():
        try:
            return await _notify_new_wind_scenario()
        except Exception as e:
            return {"ok": False, "error": str(e)}

    async def _release_time_text(reg_id):
        """저장된 통보문(kma_wrn_notice)에서 해당 해역의 최근 해제 → '2일 04:00 발표 · 06:00 해제'"""
        since = (datetime.now(KST) - timedelta(days=1)).strftime("%Y%m%d%H%M")
        notices = await _sb_get(f"kma_wrn_notice?select=events&tm_fc=gte.{since}&order=tm_fc.desc,tm_seq.desc")
        rel = [e for n in (notices if isinstance(notices, list) else []) for e in (n.get("events") or [])
               if e.get("zone_id") == reg_id and e.get("action") in ("base_release", "release")]
        if not rel:
            return ""
        fc, ed = str(rel[0]["tmFc"]), str(rel[0]["tmEf"])
        day = "" if fc[6:8] == ed[6:8] else f"{int(ed[6:8])}일 "
        return f"{int(fc[6:8])}일 {fc[8:10]}:{fc[10:12]} 발표 · {day}{ed[8:10]}:{ed[10:12]} 해제"

    async def _update_wrn_zones():
        """통보문에서 평수구역·연안바다 제외/해제/발표를 읽어 전국 wrn_zone_status 갱신, 알림 대상 구역은 푸시"""
        import httpx, json as _json
        from .wrn_notice import NOTICE_STNS, ZONE_NAME, SUB_PARENT, parse_notice, build_status
        from .push_zones import SUB_ZONES, wants_notice
        now = datetime.now(KST)
        yday, today = (now - timedelta(days=1)).strftime("%Y%m%d"), now.strftime("%Y%m%d")
        now_digits = now.strftime("%Y%m%d%H%M")

        seen_rows = await _sb_get(f"kma_wrn_notice?select=stn_id,tm_fc,tm_seq&tm_fc=gte.{yday}0000")
        seen = {(r["stn_id"], r["tm_fc"], r["tm_seq"]) for r in seen_rows} if isinstance(seen_rows, list) else set()
        any_row = await _sb_get("kma_wrn_notice?select=tm_fc&limit=1")
        first_run = not (isinstance(any_row, list) and any_row)
        new_events = []
        async with httpx.AsyncClient(timeout=15) as client:
            for stn in NOTICE_STNS:
                try:
                    r = await client.get("https://apis.data.go.kr/1360000/WthrWrnInfoService/getWthrWrnMsg", params={
                        "serviceKey": WRN_SERVICE_KEY, "pageNo": "1", "numOfRows": "100", "dataType": "JSON",
                        "stnId": str(stn), "fromTmFc": yday, "toTmFc": today})
                    body = r.json()["response"].get("body") or {}
                    items = (body.get("items") or {}).get("item") or []
                except Exception as e:
                    print(f"[통보문] {stn} 조회 실패: {e}")
                    continue
                for it in items:
                    key = (stn, str(it.get("tmFc")), int(it.get("tmSeq") or 0))
                    if key in seen:
                        continue
                    events, unparsed = parse_notice(it)
                    await _sb_post("kma_wrn_notice", {
                        "stn_id": stn, "tm_fc": key[1], "tm_seq": key[2], "title": it.get("t1"),
                        "t1": it.get("t1"), "t2": it.get("t2"), "t3": it.get("t3"), "other": it.get("other"),
                        "raw": it, "events": events, "unparsed": unparsed or None})
                    if unparsed:
                        print(f"[통보문] 읽지 못한 평수구역 표기 {key}: {unparsed}")
                    new_events += events

        # 최근 7일 통보문 기록 + 현재 특보(wrn_now_data)로 구역 상태 계산
        since = (now - timedelta(days=7)).strftime("%Y%m%d0000")
        notices = await _sb_get(f"kma_wrn_notice?select=events&tm_fc=gte.{since}&order=tm_fc.asc,tm_seq.asc")
        events = [e for n in (notices if isinstance(notices, list) else []) for e in (n.get("events") or [])]
        cache = await _sb_get("external_api_cache?id=eq.wb-warning&select=payload")
        rows = ((cache[0].get("payload") or {}).get("rows") if isinstance(cache, list) and cache else None) or []
        latest = {}
        for r in rows:
            k = (r.get("regId"), r.get("wrn", ""), r.get("lvl") == "예비")
            if k not in latest or str(latest[k].get("tmFc", "")) < str(r.get("tmFc", "")):
                latest[k] = r
        base = {}
        for r in latest.values():
            if r.get("cmd") in ("해제", "대치해제", "변경해제"):
                continue
            base.setdefault(r.get("regId"), []).append({k: str(r.get(k) or "") for k in ("wrn", "lvl", "cmd", "tmFc", "tmEf", "edTm")})
        status = build_status(base, events, now_digits)

        stored = await _sb_get("wrn_zone_status?select=zone_id,warnings,note")
        stored = {r["zone_id"]: r for r in stored} if isinstance(stored, list) else {}
        upserts, history = [], []
        for zid, st in status.items():
            old = stored.get(zid)
            if old and old.get("warnings") == st["warnings"] and (old.get("note") or "") == st["note"]:
                continue
            upserts.append({"zone_id": zid, "zone_name": ZONE_NAME.get(zid), "parent_id": SUB_PARENT.get(zid),
                            "warnings": st["warnings"], "note": st["note"],
                            "source": "통보문" if st["note"] else "wrn_now_data", "updated_at": now.isoformat()})
            if old or st["warnings"]:
                history.append({"zone_id": zid, "zone_name": ZONE_NAME.get(zid),
                                "before": (old or {}).get("warnings"), "after": st["warnings"], "reason": st["note"] or None})
        if upserts:
            await _sb_upsert("wrn_zone_status", upserts, "zone_id")
        if history:
            await _sb_post("wrn_zone_history", history)

        # 새로 읽은 제외·해제 중 알림 대상 평수구역만 푸시 (처음 실행 때는 기존 통보문이라 보내지 않음)
        if first_run:
            return
        subs = None
        for e in new_events:
            if e["zone_id"] not in SUB_ZONES:
                continue
            t = e.get("tmEf", "")
            when = f"{int(t[6:8])}일 {t[8:10]}:{t[10:12]}" if len(t) >= 12 else ""
            if e["action"] == "exclude":
                title, body = f"[진도 운항관리] {e['level']} 제외", f"{ZONE_NAME[e['zone_id']]}\n{ZONE_NAME[e['parent_id']]} 특보에서 제외"
            elif e["action"] == "include":
                title, body = f"[진도 운항관리] {e['level']} 발표", f"{ZONE_NAME[e['zone_id']]}" + (f"\n{when} 발효" if when else "")
            else:
                title, body = f"[진도 운항관리] {e['level']} 해제", f"{ZONE_NAME[e['zone_id']]}" + (f"\n{when} 해제" if when else "")
            if subs is None:
                subs = await _sb_get("push_subscriptions?select=endpoint,p256dh,auth,zones")
            for s in subs:
                if not wants_notice(s, e["zone_id"], e["action"]):
                    continue
                await asyncio.to_thread(_send_push, {"endpoint": s["endpoint"], "keys": {"p256dh": s["p256dh"], "auth": s["auth"]}},
                                        title, body, f"sub-{e['zone_id']}-{e['action']}-{e['tmFc']}")

    @app.get("/api/push/check-warnings")
    async def push_check_warnings():
        """Render Cron Job이 5분마다 호출 → 특보 변경 감지 후 푸시 발송"""
        import hashlib, json as _json, time as _time

        if _time.time() - _tide_prefill_state["last"] > 3600:
            _tide_prefill_state["last"] = _time.time()
            asyncio.create_task(_prefill_tide_months())

        try:
            await _notify_new_wind_scenario()
        except Exception as e:
            print(f"시나리오 알림 확인 실패: {e}")

        try:
            await _update_wrn_zones()
        except Exception as e:
            print(f"통보문 평수구역 갱신 실패: {e}")

        from .push_zones import DEFAULT_ZONES, SUB_ZONES, ZONES as PUSH_ZONES, wants_status
        from .wrn_notice import SUB_PARENT
        LEVEL_TEXT = {"주의": "주의보", "경보": "경보", "예비": "예비특보"}
        PRE_BANDS = {"0259": "00-03", "0559": "03-06", "0859": "06-09", "1159": "09-12", "1459": "12-15", "1759": "15-18",
                     "2059": "18-21", "2359": "21-24", "0558": "00-06", "1158": "06-12", "1758": "12-18", "2358": "18-24", "1458": "12-18"}

        cache = await _sb_get("external_api_cache?id=eq.wb-warning&select=payload")
        rows = ((cache[0].get("payload") or {}).get("rows") if isinstance(cache, list) and cache else None)
        if not isinstance(rows, list):
            return {"ok": False, "error": "wb-warning 특보 자료 없음"}

        # 평수구역·연안바다는 wrn_now_data에 없어 통보문으로 계산한 상태(wrn_zone_status)를 쓴다
        zone_rows = await _sb_get("wrn_zone_status?select=zone_id,warnings&parent_id=not.is.null")
        if not isinstance(zone_rows, list):
            return {"ok": False, "error": "wrn_zone_status 자료 없음"}
        rows = [r for r in rows if r.get("regId") not in SUB_ZONES] + [
            {**w, "regId": z["zone_id"]} for z in zone_rows if z.get("zone_id") in SUB_ZONES for w in (z.get("warnings") or [])]

        # 구역·특보종류·(예비/특보)별 최신 발표만 남기고 해제된 것은 제외
        latest = {}
        for r in rows:
            reg = r.get("regId")
            if reg not in PUSH_ZONES:
                continue
            k = (reg, r.get("wrn", ""), "예비" if r.get("lvl") == "예비" else "특보")
            if k not in latest or str(latest[k].get("tmFc", "")) < str(r.get("tmFc", "")):
                latest[k] = r
        warnings = []
        for r in latest.values():
            if r.get("cmd") in ("해제", "대치해제", "변경해제"):
                continue
            warnings.append({
                "regId": r.get("regId"),
                "level": f"{r.get('wrn', '')}{LEVEL_TEXT.get(r.get('lvl'), r.get('lvl', ''))}",
                "tmEf": str(r.get("tmEf") or ""),
                "pre": r.get("lvl") == "예비",
            })
        warnings.sort(key=lambda w: (w["regId"], w["level"]))
        current_hash = "v2:" + hashlib.md5(_json.dumps(warnings, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

        prev_rows = await _sb_get("warning_snapshot?id=eq.1&select=hash,data")
        prev_hash = prev_rows[0].get("hash", "") if prev_rows else ""
        prev_data = prev_rows[0].get("data", []) if prev_rows else []

        if current_hash == prev_hash:
            return {"changed": False, "warnings": len(warnings)}

        from datetime import datetime as _dt, timezone as _tz
        await _sb_upsert("warning_snapshot", {"id": 1, "hash": current_hash, "data": warnings, "updated_at": _dt.now(_tz.utc).isoformat()}, on_conflict="id")

        # 이전 형식(전국 해역) 저장본이면 알림 없이 기준만 새로 잡음
        if not prev_hash or any("regId" not in w for w in (prev_data or [])):
            return {"changed": True, "reason": "초기화", "warnings": len(warnings), "sent": 0}

        key = lambda w: (w.get("regId"), w.get("level"))
        prev_keys = {key(w) for w in prev_data}
        cur_keys = {key(w) for w in warnings}
        new_warnings = [w for w in warnings if key(w) not in prev_keys]
        removed_warnings = [w for w in prev_data if key(w) not in cur_keys]
        if not prev_hash.startswith("v2:"):
            # 구역을 늘린 뒤 첫 확인: 새로 추가된 구역에 이미 내려져 있던 특보는 알리지 않는다
            new_warnings = [w for w in new_warnings if w["regId"] in DEFAULT_ZONES and w["regId"] not in SUB_ZONES]

        # 예비특보가 같은 종류의 주의보·경보로 바뀐 경우는 '예비특보 해제'로 알리지 않음
        def _wrn(level):
            for suffix in ("예비특보", "주의보", "경보"):
                if level.endswith(suffix):
                    return level[: -len(suffix)]
            return level
        upgraded = {(w.get("regId"), _wrn(w.get("level", ""))) for w in warnings if not w.get("pre")}
        removed_warnings = [w for w in removed_warnings
                            if not (w.get("pre") and (w.get("regId"), _wrn(w.get("level", ""))) in upgraded)]
        if not new_warnings and not removed_warnings:
            return {"changed": True, "reason": "내용변경", "sent": 0}

        def _when(w):
            ts = w.get("tmEf", "")
            if len(ts) < 12:
                return ""
            if w.get("pre"):
                band = PRE_BANDS.get(ts[8:12])
                return f"{int(ts[6:8])}일 {band}시 예상" if band else ""
            return f"{int(ts[6:8])}일 {ts[8:10]}:{ts[10:12]} 발효"

        def _zone(w):
            return PUSH_ZONES.get(w.get("regId"), w.get("regId"))

        # 특보 1건마다 알림 1개 (tag를 건별로 달리해야 폰에서 서로 덮어쓰지 않음)
        messages = []
        # 같은 구역·같은 종류의 경보↔주의보 교체는 '해제'+'발표' 2건 대신 '변경' 1건으로 알림
        changed_pairs = []
        for nw in [w for w in new_warnings if not w.get("pre")]:
            ow = next((w for w in removed_warnings if not w.get("pre") and w.get("regId") == nw.get("regId")
                       and _wrn(w.get("level", "")) == _wrn(nw.get("level", ""))), None)
            if ow:
                changed_pairs.append((ow, nw))
        for ow, nw in changed_pairs:
            new_warnings = [w for w in new_warnings if w is not nw]
            removed_warnings = [w for w in removed_warnings if w is not ow]
            when = _when(nw)
            messages.append((f"[진도 운항관리] {ow['level']} → {nw['level']} 변경", _zone(nw) + (f"\n{when}" if when else ""),
                             f"chg-{nw['regId']}-{nw['level']}", nw["regId"]))
        for w in new_warnings:
            when = _when(w)
            messages.append((f"[진도 운항관리] {w['level']} 발표", _zone(w) + (f"\n{when}" if when else ""), f"on-{w['regId']}-{w['level']}", w["regId"]))
        for w in removed_warnings:
            when = "" if w.get("pre") else await _release_time_text(w.get("regId"))
            if when and w["regId"] in SUB_ZONES:
                continue  # 평수구역만 따로 해제된 통보문은 _update_wrn_zones에서 이미 알림
            if not when and not w.get("pre") and w["regId"] in SUB_ZONES:
                when = await _release_time_text(SUB_PARENT[w["regId"]])
            messages.append((f"[진도 운항관리] {w['level']} 해제", _zone(w) + (f"\n{when}" if when else ""), f"off-{w['regId']}-{w['level']}", w["regId"]))

        subs = await _sb_get("push_subscriptions?select=endpoint,p256dh,auth,zones")
        sent = 0
        for title, body, tag, zone_id in messages:
            for s in subs:
                if not wants_status(s, zone_id):
                    continue
                ok = await asyncio.to_thread(_send_push, {"endpoint": s["endpoint"], "keys": {"p256dh": s["p256dh"], "auth": s["auth"]}}, title, body, tag)
                if ok:
                    sent += 1

        return {"changed": True, "new": len(new_warnings), "removed": len(removed_warnings), "sent": sent}

    @app.get("/api/ferry/schedule")
    async def get_ferry_schedule(rlvtYmd: str = "", pageNo: int = 1, numOfRows: int = 1000):
        """여객선 운항 일정 API 프록시 (CORS 우회)"""
        FERRY_API_URL = "https://apis.data.go.kr/B554035/oprt-schd-info-v2/get-oprt-schd-info-v2"
        FERRY_SERVICE_KEY = "4063f2c2047eaf451ca47bba11369c953e228d145a62d2be87ad7af1d0f3960f"
        import urllib.request
        from urllib.parse import urlencode
        def _fetch():
            params = urlencode({
                "serviceKey": FERRY_SERVICE_KEY,
                "pageNo": str(pageNo),
                "numOfRows": str(numOfRows),
                "dataType": "JSON",
                "rlvtYmd": rlvtYmd or shared_client.now().strftime("%Y%m%d"),
            })
            url = f"{FERRY_API_URL}?{params}"
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode())
        try:
            return await asyncio.to_thread(_fetch)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"여객선 API 오류: {exc}") from exc

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request) -> HTMLResponse:
        query1_snapshot = query1_snapshot_service.get_snapshot()
        return templates.TemplateResponse(
            request,
            "settings.html",
            {
                "settings_json": json.dumps(app_settings.runtime_config.as_dict(), ensure_ascii=False),
                "column_sizes_json": json.dumps(query1_column_sizes, ensure_ascii=False),
                "column_defs_json": json.dumps(QUERY1_COLUMN_DEFS, ensure_ascii=False),
                "snapshot_json": json.dumps(query1_snapshot.model_dump(mode="json", by_alias=True), ensure_ascii=False),
            },
        )

    @app.get("/api/settings")
    async def get_runtime_settings():
        return app_settings.runtime_config.as_dict()

    @app.put("/api/settings")
    async def save_runtime_settings(request: Request):
        data = await request.json()
        app_settings.runtime_config.update(data)
        return app_settings.runtime_config.as_dict()

    @app.get("/api/area-warnings/warning-map.png")
    async def get_area_warning_map():
        path = area_warning_snapshot_service.get_warning_map_path()
        if path is None:
            raise HTTPException(status_code=404, detail="Warning map cache is empty.")
        return FileResponse(path, media_type="image/png")

    @app.get("/api/kma/warning-map.png")
    async def get_kma_warning_map_image():
        """기상청 API 허브 특보 현황도 이미지를 실시간으로 프록시합니다."""
        try:
            now = shared_client.now()
            image_bytes = await asyncio.to_thread(
                shared_client.fetch_kma_warning_map_image, now
            )
            return Response(content=image_bytes, media_type="image/png")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"KMA API 오류: {exc}") from exc

    return app


app = create_app()
