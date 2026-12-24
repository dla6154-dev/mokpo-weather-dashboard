"""진도 운항관리 앱의 특보 알림 구역과 구독자별 발송 여부.

구독자마다 push_subscriptions.zones에 고른 구역(REG_ID 목록)이 있고, 없으면(null) 기본 8개 구역을 받는다.
ZONES는 앱 index.html의 SHIPINFO_WARNING_ZONE_CANDIDATES와 같은 목록이어야 한다.
"""
from .wrn_notice import SUB_PARENT

DEFAULT_ZONES = ("S1231500", "S2210500", "S2211400", "S1232210", "S2211200", "S1322100", "S1323100", "S2320400")
ZONES = {
    "S1231300": "전남북부서해앞바다",
    "S2210300": "전남북부서해앞바다 평수",
    "S1231400": "전남중부서해앞바다",
    "S2211400": "전남중부서해앞바다 앞평수",
    "S2211300": "전남중부서해앞바다 먼평수",
    "S1231500": "전남남부서해앞바다",
    "S2210500": "전남남부서해앞바다 평수",
    "S1232110": "서해남부북쪽안쪽먼바다",
    "S1232120": "서해남부북쪽바깥먼바다",
    "S1232210": "서해남부남쪽안쪽먼바다",
    "S2211200": "조도부근 평수구역",
    "S1232220": "서해남부남쪽바깥먼바다",
    "S1321100": "전남서부남해앞바다",
    "S2310700": "전남서부남해앞바다 평수",
    "S1321200": "전남동부남해앞바다",
    "S2310800": "전남동부남해앞바다 서부평수",
    "S2310900": "전남동부남해앞바다 동부평수",
    "S1322100": "남해서부서쪽먼바다",
    "S2330100": "추자도 연안바다",
    "S1322200": "남해서부동쪽먼바다",
    "S1323100": "제주도북부앞바다",
    "S2320400": "제주도북부앞바다 연안바다",
    "S1323200": "제주도동부앞바다",
    "S1323300": "제주도남부앞바다",
    "S1323400": "제주도서부앞바다",
}
SUB_ZONES = {z for z in ZONES if SUB_PARENT.get(z)}


def clean_zones(value):
    """앱이 보낸 구역 목록 확인. 고르지 않았거나 쓸 수 있는 구역이 없으면 None(기본 구역)."""
    if not isinstance(value, list):
        return None
    zones = [z for z in dict.fromkeys(str(v) for v in value) if z in ZONES]
    return zones or None


def _selected(sub):
    return set(sub.get("zones") or DEFAULT_ZONES)


def wants_status(sub, zone_id):
    """구역 상태가 바뀐 알림(발표·변경·해제)을 받을 구독자인지.

    평수구역은 상위 해역도 골랐으면 상위 해역 알림이 이미 가므로 보내지 않는다.
    """
    zones = _selected(sub)
    return zone_id in zones and SUB_PARENT.get(zone_id) not in zones


def wants_notice(sub, zone_id, action):
    """통보문의 평수구역 제외·발표·해제 알림을 받을 구독자인지.

    제외·발표는 상위 해역 알림을 함께 받는 사람에게만 필요하다. 평수구역만 고른 사람은 wants_status로 받는다.
    """
    zones = _selected(sub)
    return zone_id in zones and (action == "release" or SUB_PARENT.get(zone_id) in zones)
