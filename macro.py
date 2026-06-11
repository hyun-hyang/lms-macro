#!/usr/bin/env python3
"""
고려대 LMS (mylms.korea.ac.kr, Canvas 기반) 강의영상 자동 재생 매크로.

- 실제 Chrome(channel="chrome")을 헤드풀로 띄워 상용 코덱(H.264/AAC) 영상 재생 보장
- persistent context로 로그인 세션(쿠키)을 디스크에 저장 → 1회 수동 로그인 후 재사용
- 영상을 1배속 실시간으로 끝까지 재생(절대 seek 안 함) → LMS 진도/시청시간 인정 보호
- 끝나면 Canvas "다음" 버튼으로 이동, 현재 영상부터 모듈 끝까지 반복

사용법:
    python macro.py                 # config 따라 모듈 끝까지
    python macro.py --limit 1       # 영상 1편만 (첫 검증용)
    python macro.py --url <URL>     # 시작 URL 지정
    python macro.py --login         # 로그인/세션 저장만 하고 종료
"""

from __future__ import annotations

import argparse
import re
import sys
import time
import tomllib
import urllib.request
from pathlib import Path

from playwright.sync_api import (
    Error as PWError,
    Frame,
    Page,
    TimeoutError as PWTimeout,
    sync_playwright,
)

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "config.toml"


# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------
def load_config(path: Path) -> dict:
    defaults = {
        "start_url": "https://mylms.korea.ac.kr/",
        "speed": 1.0,
        "mute": True,
        "headless": False,
        "user_data_dir": str(HERE / ".chrome-profile"),
        "per_item_timeout_min": 180,       # 영상 1편 안전 타임아웃(분)
        "stall_seconds": 40,               # 재생위치가 이 시간 동안 안 늘면 멈춤으로 간주
        "next_button_selector": "",        # 비우면 표준 셀렉터 자동 탐색
        "video_selector": "video",
        "skip_non_video": True,            # 영상 없는 항목은 다음으로 스킵
        "play_button_selector": "",        # 비우면 kucom 표준 재생버튼 자동 탐색
        "min_real_duration": 5,            # 이보다 긴 video를 "진짜 강의영상"으로 간주(preloader 제외)
        "resume_choice": "yes",            # 이어보기 팝업: yes=이어서, no=처음부터
        "ntfy_topic": "",                  # ntfy.sh 토픽 (비우면 알림 끔)
        "ntfy_server": "https://ntfy.sh",
        "attendance_url": "",              # 출결현황 URL (비우면 자동 탐색)
    }
    if path.exists():
        with open(path, "rb") as f:
            defaults.update(tomllib.load(f))
    return defaults


def log(msg: str) -> None:
    print(f"[macro] {msg}", flush=True)


# ---------------------------------------------------------------------------
# 폰 알림 (ntfy.sh)
# ---------------------------------------------------------------------------
def notify(cfg: dict, message: str) -> None:
    """ntfy.sh로 폰 푸시. 토픽 없으면 조용히 무시. (본문 UTF-8, 헤더는 ASCII만)"""
    topic = (cfg.get("ntfy_topic") or "").strip()
    if not topic:
        return
    server = (cfg.get("ntfy_server") or "https://ntfy.sh").rstrip("/")
    try:
        req = urllib.request.Request(
            f"{server}/{topic}",
            data=message.encode("utf-8"),
            method="POST",
            headers={"Tags": "books", "Title": "LMS auto-watch"},
        )
        urllib.request.urlopen(req, timeout=10)
        log(f"  📲 알림 전송: {message}")
    except Exception as e:  # 알림 실패가 본 작업을 막지 않게
        log(f"  (ntfy 알림 실패: {e})")


# ---------------------------------------------------------------------------
# 출결현황 (X/Y 진행도)
# ---------------------------------------------------------------------------
def course_base_url(url: str) -> str:
    """.../courses/<id>/... → .../courses/<id>"""
    m = re.search(r"(https?://[^/]+/courses/\d+)", url)
    return m.group(1) if m else url


def resolve_attendance_url(page: Page, cfg: dict) -> str:
    """좌측 '출결현황' 메뉴를 눌러 출결 페이지 URL을 알아낸다. (config에 있으면 그걸 사용)"""
    if cfg.get("attendance_url"):
        return cfg["attendance_url"]
    base = course_base_url(cfg["start_url"])
    try:
        page.goto(base, wait_until="domcontentloaded")
        page.wait_for_timeout(2000)
        loc = page.get_by_role("link", name="출결현황", exact=False).first
        if loc.count() == 0:
            loc = page.get_by_text("출결현황", exact=False).first
        if loc.count() == 0:
            return ""
        with page.expect_navigation(wait_until="domcontentloaded", timeout=20000):
            loc.click()
        page.wait_for_timeout(1500)
        return page.url
    except (PWError, PWTimeout):
        return ""


def get_attendance(page: Page, attend_url: str) -> dict | None:
    """출결현황을 새 탭으로 열어 {done,total} 파싱. 메인 페이지는 건드리지 않음."""
    if not attend_url:
        return None
    ap = page.context.new_page()
    try:
        ap.goto(attend_url, wait_until="domcontentloaded")
        ap.wait_for_timeout(2500)
        for fr in ap.frames:
            try:
                txt = fr.evaluate("document.body ? document.body.innerText : ''")
            except PWError:
                continue
            m_tot = re.search(r"총\s*학습요소\s*수\s*(\d+)", txt)
            if not m_tot:
                continue
            total = int(m_tot.group(1))
            m_att = re.search(r"출석\s*(\d+)", txt)
            m_no = re.search(r"미결\s*(\d+)", txt)
            if m_att:
                done = int(m_att.group(1))
            elif m_no:
                done = total - int(m_no.group(1))
            else:
                done = None
            return {"done": done, "total": total}
    except (PWError, PWTimeout):
        return None
    finally:
        try:
            ap.close()
        except PWError:
            pass
    return None


# ---------------------------------------------------------------------------
# 영상 탐색 / 재생
# ---------------------------------------------------------------------------
def find_video_frame(page: Page, selector: str, timeout_s: float = 25.0):
    """모든 frame을 순회하며 <video>를 가진 frame을 찾는다. (frame, count) 또는 (None, 0)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for frame in page.frames:
            try:
                count = frame.evaluate(
                    "(sel) => document.querySelectorAll(sel).length", selector
                )
            except PWError:
                continue
            if count and count > 0:
                return frame, count
        page.wait_for_timeout(800)
    return None, 0


def describe_frames(page: Page) -> None:
    """discovery: 현재 페이지의 frame 구조를 로그로 출력."""
    log(f"frame 개수: {len(page.frames)}")
    for i, fr in enumerate(page.frames):
        try:
            vids = fr.evaluate("document.querySelectorAll('video').length")
        except PWError:
            vids = "?"
        log(f"  frame[{i}] url={fr.url[:90]!r} video={vids}")


_JS_MODULE_ITEMS = """
() => {
  const out = [];
  document.querySelectorAll('.context_module_item').forEach((el) => {
    const a = el.querySelector('a.ig-title, a.title, a[href*="/items/"]');
    const href = a ? a.getAttribute('href') : '';
    const title = a ? (a.textContent || '').trim() : (el.textContent || '').trim().slice(0,40);
    const icon = el.querySelector('.module-item-status-icon, .ig-row .completion_requirement, .requirement-description');
    const itemcls = el.className || '';
    out.push({
      id: el.id,
      cls: itemcls.slice(0, 80),
      title: title.slice(0, 50),
      href: href,
      iconTitle: icon ? (icon.getAttribute('title') || icon.textContent || '').trim().slice(0,30) : ''
    });
  });
  return out;
}
"""


_JS_ITEM_LINKS = """
() => {
  const out = [];
  const seen = new Set();
  document.querySelectorAll('a[href*="/modules/items/"]').forEach((a) => {
    const href = a.getAttribute('href') || '';
    const m = href.match(/\\/modules\\/items\\/(\\d+)/);
    if (!m) return;
    const id = m[1];
    if (seen.has(id)) return;
    seen.add(id);
    const title = (a.textContent || '').trim();
    let row = a.closest('li, tr, .xn-learning-item, .syllabus-item, div');
    let rowtxt = row ? (row.textContent || '').replace(/\\s+/g,' ').trim() : '';
    out.push({
      id, title: title.slice(0, 50), href,
      done: /완료|출석/.test(rowtxt) && !/미완료|미결/.test(rowtxt),
      rowtxt: rowtxt.slice(0, 80)
    });
  });
  return out;
}
"""


def modules_dump(page: Page, cfg: dict) -> None:
    base = course_base_url(cfg["start_url"])
    # 주차학습 메뉴 클릭 시도
    page.goto(base, wait_until="domcontentloaded")
    page.wait_for_timeout(2000)
    for name in ["주차학습", "모듈", "수업 계획서"]:
        try:
            loc = page.get_by_role("link", name=name, exact=False).first
            if loc.count() == 0:
                loc = page.get_by_text(name, exact=False).first
            if loc.count() == 0:
                log(f"[{name}] 메뉴 없음")
                continue
            with page.expect_navigation(wait_until="domcontentloaded", timeout=20000):
                loc.click()
            page.wait_for_timeout(3500)
            log(f"[{name}] → {page.url}")
            total = 0
            for fr in page.frames:
                try:
                    items = fr.evaluate(_JS_ITEM_LINKS)
                except PWError:
                    continue
                if items:
                    total += len(items)
                    log(f"  frame {fr.url[:55]!r}: items/ 링크 {len(items)}개")
                    for it in items[:50]:
                        log(f"    done={it['done']} #{it['id']} {it['title']!r}")
            log(f"[{name}] 총 {total}개 링크")
            page.goto(base, wait_until="domcontentloaded")
            page.wait_for_timeout(1500)
        except (PWError, PWTimeout) as e:
            log(f"[{name}] 실패: {e}")


def attend(page: Page, cfg: dict) -> None:
    """출결현황 / 오프라인 출결 페이지를 찾아 URL과 내용을 덤프 (X/Y 소스 파악용)."""
    base = course_base_url(cfg["start_url"])
    page.goto(base, wait_until="domcontentloaded")
    page.wait_for_timeout(2500)
    log(f"코스 홈: {page.url}")
    for name in ["출결현황", "오프라인 출결", "출석현황", "출석"]:
        try:
            loc = page.get_by_role("link", name=name, exact=False).first
            if loc.count() == 0:
                loc = page.get_by_text(name, exact=False).first
            if loc.count() == 0:
                log(f"  [{name}] 메뉴 없음")
                continue
            with page.expect_navigation(wait_until="domcontentloaded", timeout=20000):
                loc.click()
            page.wait_for_timeout(3000)
            log(f"  [{name}] 클릭 → URL: {page.url}")
            # 각 영상 링크 + 완료표시 덤프
            for fr in page.frames:
                if "attendance" not in fr.url and "lecture" not in fr.url:
                    continue
                try:
                    rows = fr.evaluate(_JS_ATTEND_LIST)
                except PWError:
                    continue
                if rows:
                    log(f"    [{name}] {fr.url[:55]!r} 링크 {len(rows)}개:")
                    for r in rows:
                        log(f"      done={r['done']} {r['txt']!r} -> {r['href'][:70]!r}")
            page.goto(base, wait_until="domcontentloaded")
            page.wait_for_timeout(2000)
        except (PWError, PWTimeout) as e:
            log(f"  [{name}] 실패: {e}")


def probe(page: Page, cfg: dict) -> None:
    """재생버튼 클릭 후 video들이 시간에 따라 어떻게 로드되는지 관찰."""
    page.goto(cfg["start_url"], wait_until="domcontentloaded")
    page.wait_for_timeout(3000)
    frame, count = find_video_frame(page, cfg["video_selector"], timeout_s=20)
    if frame is None:
        log("✗ video frame 못 찾음")
        return
    log(f"video frame 발견 (video {count}개). 재생버튼 클릭 시도...")
    clicked = click_player_play(frame, cfg)
    log(f"재생버튼 클릭 결과: {clicked}")

    for step in range(10):  # 약 30초 관찰
        page.wait_for_timeout(3000)
        try:
            vids = frame.evaluate(_JS_LIST, cfg["video_selector"])
        except PWError as e:
            log(f"  [{step}] 목록 조회 실패: {e}")
            continue
        active = [v for v in vids if (v.get("ready") or 0) > 0 or v.get("src")]
        log(f"  [{step*3+3}s] 활성 video {len(active)}:")
        for v in active:
            log(f"      [{v['i']}] d={v['d']} t={v['t']} {v['w']}x{v['h']} "
                f"ready={v['ready']} paused={v['paused']} src={v['src']!r}")
        # 인트로 후(>=2틱) 보이는 컨트롤/버튼 덤프
        if step >= 1:
            try:
                btns = frame.evaluate(_JS_PLAY_BUTTONS)
                vis_btns = [b for b in btns if b.get("vis")]
                log(f"    보이는 버튼 {len(vis_btns)}: " +
                    "; ".join(f"{b['tag']}.{b['cls']}|{b['label']}({b['w']}x{b['h']})"
                              for b in vis_btns[:10]))
            except PWError:
                pass


def inspect(page: Page, cfg: dict) -> None:
    """영상을 재생하지 않고 페이지 구조만 진단 (셀렉터 검증용)."""
    page.goto(cfg["start_url"], wait_until="domcontentloaded")
    page.wait_for_timeout(2500)
    log(f"현재 URL: {page.url}")
    log(f"페이지 제목: {page.title()!r}")

    describe_frames(page)

    frame, count = find_video_frame(page, cfg["video_selector"], timeout_s=15)
    if frame is None:
        log("✗ <video> 못 찾음 (영상 없는 항목이거나 셀렉터 조정 필요)")
    else:
        log(f"✓ video {count}개 발견 — frame url={frame.url[:100]!r}")
        try:
            vids = frame.evaluate(_JS_LIST, cfg["video_selector"])
            for v in vids:
                log(f"    video[{v['i']}] d={v['d']} t={v['t']} "
                    f"{v['w']}x{v['h']} ready={v['ready']} src={v['src']!r}")
        except PWError as e:
            log(f"  video 목록 조회 실패: {e}")
        try:
            meta = frame.evaluate(_JS_STATE, cfg["video_selector"])
            log(f"  → 선택된 메인 video(최장 duration) 상태: {meta}")
        except PWError as e:
            log(f"  video 상태 조회 실패: {e}")
        # 재생버튼 후보 진단
        try:
            btns = frame.evaluate(_JS_PLAY_BUTTONS)
            log(f"  재생버튼 후보 {len(btns)}개:")
            for b in btns:
                log(f"    {b}")
        except PWError as e:
            log(f"  재생버튼 후보 조회 실패: {e}")

    # 다음 버튼 후보 점검
    override = cfg.get("next_button_selector") or ""
    selectors = ([override] if override else []) + NEXT_SELECTORS
    found_any = False
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            n = loc.count()
            if n > 0:
                vis = loc.is_visible()
                href = loc.get_attribute("href")
                log(f"  다음버튼 후보: {sel!r} count={n} visible={vis} href={href!r}")
                found_any = True
        except PWError:
            continue
    if not found_any:
        log("✗ 다음 버튼 후보 못 찾음 — 페이지 끝이거나 셀렉터 조정 필요")


# 한 frame에 video가 여러 개일 수 있다(kucom 플레이어는 11개+, 초기엔 preloader뿐).
# 항상 "duration이 가장 긴 video = 진짜 강의영상"을 동적으로 선택한다.
# evaluate는 단일 함수식이어야 하므로 헬퍼를 본문 안에 인라인한다.
_MAIN_FN = """
  const __mainVideo = (sel) => {
    const vs = Array.from(document.querySelectorAll(sel || 'video'));
    let best = null, bestD = -1;
    for (const v of vs) {
      const d = isFinite(v.duration) ? v.duration : -1;
      if (d > bestD) { bestD = d; best = v; }
    }
    return best;
  };
"""

# JS: 가장 긴 video를 1배속으로 재생 시작. seek 절대 안 함.
_JS_START = "([sel, speed, mute]) => {" + _MAIN_FN + """
  const v = __mainVideo(sel);
  if (!v) return {ok: false};
  try { v.muted = !!mute; } catch (e) {}
  try { v.playbackRate = speed; } catch (e) {}
  const p = v.play();
  if (p && p.catch) p.catch(() => {});
  return {ok: true, duration: v.duration, paused: v.paused};
}"""

# JS: 가장 긴 video의 현재 재생 상태 조회.
_JS_STATE = "(sel) => {" + _MAIN_FN + """
  const v = __mainVideo(sel);
  if (!v) return null;
  return {
    t: v.currentTime, d: v.duration, ended: v.ended,
    paused: v.paused, rate: v.playbackRate, ready: v.readyState
  };
}"""

# JS: 멈춰있으면 play()만 재호출(seek 금지).
_JS_RESUME = "([sel, speed, mute]) => {" + _MAIN_FN + """
  const v = __mainVideo(sel);
  if (!v) return false;
  try { v.muted = !!mute; } catch (e) {}
  try { v.playbackRate = speed; } catch (e) {}
  if (v.paused && !v.ended) {
    const p = v.play();
    if (p && p.catch) p.catch(() => {});
  }
  return true;
}"""

# JS: 진단용 — 재생버튼처럼 보이는 요소 후보.
_JS_PLAY_BUTTONS = """
() => {
  const out = [];
  const cands = document.querySelectorAll(
    "button, [role=button], [class*=play i], [id*=play i], [aria-label*=play i], [class*=btn i]"
  );
  cands.forEach((el) => {
    const cls = (el.className && el.className.toString) ? el.className.toString() : '';
    const r = el.getBoundingClientRect();
    const vis = r.width > 0 && r.height > 0;
    const txt = (el.getAttribute('aria-label') || el.title || el.textContent || '').trim().slice(0, 30);
    out.push({
      tag: el.tagName.toLowerCase(),
      cls: cls.slice(0, 50),
      id: (el.id || '').slice(0, 30),
      label: txt,
      vis, w: Math.round(r.width), h: Math.round(r.height)
    });
  });
  return out.slice(0, 25);
}
"""

# JS: 출결현황 프레임에서 각 영상 행의 (제목, 링크, 완료여부) 추출.
_JS_ATTEND_LIST = """
() => {
  const rows = [];
  document.querySelectorAll('a[href]').forEach((a) => {
    const href = a.getAttribute('href') || '';
    const txt = (a.textContent || '').trim();
    if (!txt || txt.length < 2) return;
    if (!/item|modules|content|view|lecture|\\d{5,}/i.test(href)) return;
    let row = a.closest('tr, li, .row, div');
    let rowtxt = row ? (row.textContent || '').trim() : '';
    rows.push({
      txt: txt.slice(0, 50),
      href: href,
      done: /출석|완료/.test(rowtxt),
      rowtxt: rowtxt.replace(/\\s+/g, ' ').slice(0, 70)
    });
  });
  return rows.slice(0, 100);
}
"""

# JS: 학습 진행 상태(완료/미완료) 파싱. 해당 텍스트가 있는 frame에서 실행.
_JS_PROGRESS = """
() => {
  const txt = (document.body ? document.body.innerText : '') || '';
  const m = txt.match(/학습\\s*진행\\s*상태[:\\s]*([^\\n(]*)\\(([\\d.]+)%\\)\\s*(미완료|완료)/);
  if (m) return {found: true, time: m[1].trim(), pct: parseFloat(m[2]), status: m[3]};
  if (/미완료/.test(txt)) return {found: true, status: '미완료', pct: null};
  return {found: false};
}
"""

# JS: 이어보기 팝업의 Yes/No 버튼 클릭.
# 인트로 후 "You were watching this content before. Continue...?" (Yes/No) 팝업이
# 본영상 로딩을 막는다. choice='yes'면 이어보기, 'no'면 처음부터.
_JS_DIALOG = """
(choice) => {
  const yes = ['yes','ok','예','계속','이어보기','확인','continue','start'];
  const no  = ['no','cancel','아니오','아니요','처음부터','처음'];
  const wanted = (choice === 'no') ? no : yes;
  const els = document.querySelectorAll('button, a, div, span');
  // 1순위: 자식 없는 leaf + 정확히 일치
  for (const el of els) {
    if (el.children.length !== 0) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 20 || r.height < 12) continue;
    const t = (el.textContent || '').trim().toLowerCase();
    if (wanted.includes(t)) { el.click(); return {clicked: true, txt: t}; }
  }
  return {clicked: false};
}
"""

# JS: 진단용 — 화면에 보이는 모달/오버레이 후보(이어보기 팝업 등).
_JS_MODALS = """
() => {
  const out = [];
  document.querySelectorAll('div,button,a,span').forEach((el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 30 || r.height < 15) return;
    const txt = (el.textContent || '').trim();
    if (!txt) return;
    if (/이어|처음|계속|resume|continue|시작|재생|확인|동의/i.test(txt) && txt.length < 25) {
      const cls = (el.className && el.className.toString) ? el.className.toString() : '';
      out.push({tag: el.tagName.toLowerCase(), cls: cls.slice(0,40), txt: txt.slice(0,25)});
    }
  });
  return out.slice(0, 12);
}
"""

# JS: 진단용 — frame 안 모든 video 목록.
_JS_LIST = """
(sel) => Array.from(document.querySelectorAll(sel || 'video')).map((v, i) => ({
  i, d: v.duration, t: v.currentTime, w: v.videoWidth, h: v.videoHeight,
  paused: v.paused, ready: v.readyState,
  src: (v.currentSrc || v.src || '').slice(0, 60)
}))
"""


# kucom uniplayer 전면 재생버튼 후보 (클릭해야 진짜 영상이 로드되고 출석추적 시작)
PLAY_BUTTON_SELECTORS = [
    ".vc-front-screen-play-btn",
    ".vc-front-screen-btn-wrapper",
    ".vc-front-screen-btn-container",
    ".vc-vplay-container",
]


def click_player_play(frame: Frame, cfg: dict) -> bool:
    """플레이어의 전면 재생버튼을 클릭. 성공 시 True."""
    override = cfg.get("play_button_selector") or ""
    sels = ([override] if override else []) + PLAY_BUTTON_SELECTORS
    for sel in sels:
        try:
            loc = frame.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                loc.click(timeout=5000)
                log(f"  ▶ 플레이어 재생버튼 클릭 ({sel!r})")
                return True
        except (PWError, PWTimeout):
            continue
    return False


def _init_play(page: Page, frame: Frame, cfg: dict) -> float:
    """전면 재생버튼 클릭 → 이어보기 팝업 처리 → 진짜 영상 로딩 대기.
    성공 시 진짜 영상 duration(초), 실패 시 0."""
    sel = cfg["video_selector"]
    speed = float(cfg["speed"])
    mute = bool(cfg["mute"])
    min_real = float(cfg.get("min_real_duration", 5))
    resume_choice = str(cfg.get("resume_choice", "yes")).lower()

    if not click_player_play(frame, cfg):
        log("  · 전면 재생버튼 못 찾음 — JS play()로 직접 시도")

    load_deadline = time.monotonic() + 60
    real_d = 0.0
    while time.monotonic() < load_deadline:
        page.wait_for_timeout(1500)
        try:
            res = frame.evaluate(_JS_DIALOG, resume_choice)
            if res and res.get("clicked"):
                log(f"  ↪ 이어보기 팝업 '{res.get('txt')}' 클릭 (choice={resume_choice})")
        except PWError:
            pass
        try:
            st = frame.evaluate(_JS_STATE, sel)
        except PWError:
            continue
        if st and (st["d"] or 0) > min_real:
            real_d = st["d"]
            break
    if real_d <= min_real:
        return 0.0

    try:
        frame.evaluate(_JS_START, [sel, speed, mute])
    except PWError:
        return 0.0
    return real_d


def play_to_end(page: Page, cfg: dict) -> bool:
    """현재 페이지의 강의영상을 1배속으로 끝까지 재생. 완료 시 True.
    kucom 플레이어 iframe이 재생 중 리로드(체크포인트)되면 frame 핸들이 무효화되므로,
    frame이 사라지면 다시 찾아 재초기화(이어보기 Yes)하고 이어서 진행한다."""
    sel = cfg["video_selector"]
    speed = float(cfg["speed"])
    mute = bool(cfg["mute"])
    stall = float(cfg["stall_seconds"])
    resume_choice = str(cfg.get("resume_choice", "yes")).lower()
    hard_deadline = time.monotonic() + float(cfg["per_item_timeout_min"]) * 60

    reinit = 0
    max_reinit = 40          # 리로드가 잦아도 버틸 만큼 넉넉히
    max_t_seen = 0.0
    duration = 0.0

    while True:
        if time.monotonic() > hard_deadline:
            log("  ! 안전 타임아웃 초과 — 이 영상 중단")
            return False

        # 재초기화 전, 이미 완료 인정됐으면 끝 (끝 직전 리로드 시 재생 방지)
        if max_t_seen > 0:
            stat = get_status(page)
            if stat and stat.get("status") == "완료":
                log("  ✓ 학습상태 '완료' 확인 — 재생 종료")
                return True

        # (재)초기화: 플레이어 frame 찾고 재생 셋업
        frame, _ = find_video_frame(page, sel, timeout_s=30)
        if frame is None:
            reinit += 1
            log(f"  · 플레이어 frame 못 찾음 (재시도 {reinit}/{max_reinit})")
            if reinit > max_reinit:
                return False
            page.wait_for_timeout(2000)
            continue

        duration = _init_play(page, frame, cfg)
        if duration <= 0:
            reinit += 1
            log(f"  · 영상 로딩 실패 (재시도 {reinit}/{max_reinit})")
            if reinit > max_reinit:
                log("  ! 진짜 영상 로딩 실패 — 중단")
                return False
            continue

        log(f"  ▶ 재생 시작 (speed={speed}x, mute={mute}, "
            f"duration={duration:.0f}s, 진행 {max_t_seen:.0f}s~)")

        # 모니터 루프
        last_t = -1.0
        last_progress_at = time.monotonic()
        last_report = 0.0
        frame_lost = False

        while True:
            if time.monotonic() > hard_deadline:
                log("  ! 안전 타임아웃 초과 — 이 영상 중단")
                return False

            page.wait_for_timeout(1500)
            try:
                st = frame.evaluate(_JS_STATE, sel)
            except PWError:
                log("  · frame 변동 감지 → 재획득 후 이어서 진행")
                frame_lost = True
                break
            if st is None:
                frame_lost = True
                break

            t, d, ended = st["t"] or 0.0, st["d"] or 0.0, st["ended"]
            if d > 0:
                duration = d
            max_t_seen = max(max_t_seen, t)

            # 완료 판정
            if ended or (duration > 0 and t >= duration - 0.5):
                log(f"  ✓ 재생 완료 ({t:.0f}/{duration:.0f}s)")
                return True

            now = time.monotonic()
            if now - last_report >= 15:
                pct = (t / duration * 100) if duration > 0 else 0
                log(f"    … {t:.0f}/{duration:.0f}s ({pct:.0f}%) "
                    f"paused={st['paused']} rate={st['rate']}")
                last_report = now

            # 멈추면 즉시 재개(seek 금지) + 혹시 다시 뜬 팝업 Yes
            if st["paused"] and not ended:
                try:
                    frame.evaluate(_JS_DIALOG, resume_choice)
                    frame.evaluate(_JS_RESUME, [sel, speed, mute])
                except PWError:
                    frame_lost = True
                    break

            if t > last_t + 0.3:
                last_t = t
                last_progress_at = now
            elif now - last_progress_at > stall:
                log(f"    ⚠ {stall:.0f}s간 진행 없음 → play() 강제 재시도")
                try:
                    frame.evaluate(_JS_RESUME, [sel, speed, mute])
                except PWError:
                    frame_lost = True
                    break
                last_progress_at = now

        if frame_lost:
            reinit += 1
            if reinit > max_reinit:
                log(f"  ! 재초기화 한도 초과({max_reinit}) — 중단")
                return False
            page.wait_for_timeout(2500)  # 리로드 안정화 대기
            continue


# ---------------------------------------------------------------------------
# 다음으로 이동
# ---------------------------------------------------------------------------
NEXT_SELECTORS = [
    ".module-sequence-footer-button--next a",
    "a.module-sequence-footer-button--next",
    ".module-sequence-footer-right a[href]",
    "a[aria-label*='다음']",
    "a[aria-label*='Next']",
]


# 학습 상태 새로고침 버튼 텍스트 후보
REFRESH_TEXTS = ["학습 상태 확인", "학습상태 확인", "상태 확인", "새로고침"]


def refresh_status(page: Page) -> None:
    """'학습 상태 확인' 버튼이 있으면 눌러 진행상태를 갱신."""
    for fr in page.frames:
        for txt in REFRESH_TEXTS:
            try:
                loc = fr.get_by_text(txt, exact=False).first
                if loc.count() > 0 and loc.is_visible():
                    loc.click(timeout=4000)
                    page.wait_for_timeout(2500)
                    return
            except (PWError, PWTimeout):
                continue


def get_status(page: Page) -> dict | None:
    """현재 항목의 학습 진행 상태를 모든 frame에서 탐색. {status,pct,...} 또는 None."""
    for fr in page.frames:
        try:
            res = fr.evaluate(_JS_PROGRESS)
        except PWError:
            continue
        if res and res.get("found"):
            return res
    return None


def go_next(page: Page, cfg: dict) -> bool:
    """Canvas 다음 버튼 클릭. 성공 시 True, 더 없으면 False."""
    override = cfg.get("next_button_selector") or ""
    selectors = ([override] if override else []) + NEXT_SELECTORS
    for sel in selectors:
        loc = page.locator(sel).first
        try:
            if loc.count() > 0 and loc.is_visible():
                href = loc.get_attribute("href")
                log(f"  → 다음 클릭 (selector={sel!r})")
                with page.expect_navigation(wait_until="domcontentloaded", timeout=30000):
                    loc.click()
                return True
        except PWTimeout:
            # 클릭은 됐지만 네비게이션 감지 실패 가능 — URL 변화로 판단
            log("  → 다음 클릭 후 네비게이션 대기 타임아웃 (계속 진행)")
            return True
        except PWError:
            continue
    log("  ⏹ 다음 버튼 없음 — 모듈 끝으로 판단")
    return False


# ---------------------------------------------------------------------------
# 메인 루프
# ---------------------------------------------------------------------------
def collect_all_items(page: Page, cfg: dict) -> list[dict]:
    """주차학습 페이지에서 전체 항목(모든 주차)의 item 링크를 순서대로 수집."""
    base = course_base_url(cfg["start_url"])
    m = re.match(r"(https?://[^/]+)", base)
    origin = m.group(1) if m else ""
    try:
        page.goto(base, wait_until="domcontentloaded")
        page.wait_for_timeout(2000)
        loc = page.get_by_role("link", name="주차학습", exact=False).first
        if loc.count() == 0:
            loc = page.get_by_text("주차학습", exact=False).first
        if loc.count() == 0:
            return []
        with page.expect_navigation(wait_until="domcontentloaded", timeout=20000):
            loc.click()
        page.wait_for_timeout(3500)
    except (PWError, PWTimeout):
        return []
    items: list[dict] = []
    seen = set()
    for fr in page.frames:
        try:
            rows = fr.evaluate(_JS_ITEM_LINKS)
        except PWError:
            continue
        for r in rows:
            if r["id"] in seen:
                continue
            seen.add(r["id"])
            href = r["href"]
            url = href if href.startswith("http") else origin + href
            items.append({"id": r["id"], "title": r["title"], "url": url})
    return items


def _fmt_xy(att: dict | None) -> str:
    if att and att.get("done") is not None and att.get("total"):
        return f"{att['done']}/{att['total']}"
    if att and att.get("total"):
        return f"?/{att['total']}"
    return ""


def run(page: Page, cfg: dict, limit: int | None) -> None:
    # 출결현황 URL 확보 (X/Y 알림용)
    attend_url = resolve_attendance_url(page, cfg)
    att0 = get_attendance(page, attend_url) if attend_url else None
    log(f"출결현황: {_fmt_xy(att0) or '?'} (출석/총)  url={attend_url or '없음'}")

    # 전체 항목 목록 수집 (모든 주차)
    items = collect_all_items(page, cfg)
    if items:
        log(f"전체 {len(items)}개 항목 수집 — 모든 주차 순회")
    else:
        # 폴백: 목록 못 구하면 start_url부터 '다음' 체인
        log("항목 목록 수집 실패 — start_url부터 '다음' 체인 모드로 폴백")
        return run_next_chain(page, cfg, limit, attend_url)

    notify(cfg, f"▶ 전체 자동수강 시작 — {len(items)}개 중 출석 {_fmt_xy(att0) or '?'}")

    processed = 0      # 이번 실행에서 시청한 영상 수
    skipped = 0        # 이미 완료라 건너뛴 수
    for idx, it in enumerate(items, 1):
        page.goto(it["url"], wait_until="domcontentloaded")
        page.wait_for_timeout(2500)
        log(f"--- [{idx}/{len(items)}] #{it['id']} {it['title']!r}")

        status = get_status(page)
        if status:
            log(f"    학습상태: {status.get('status')} ({status.get('pct')}%)")
        if status and status.get("status") == "완료":
            log("  ✓ 이미 완료 — 건너뜀")
            skipped += 1
            continue

        frame, count = find_video_frame(page, cfg["video_selector"])
        if frame is None:
            log("  영상 없음 (과제/페이지 등) — 건너뜀")
            continue

        log(f"  영상 발견 (video {count}개)")
        ok = play_to_end(page, cfg)
        if not ok:
            log("  ! 재생/완료 실패 — 이 항목 건너뛰고 계속")
            notify(cfg, f"⚠ '{it['title'][:30]}' 재생 실패 — 건너뜀")
            continue
        processed += 1

        # 시청 후 완료 확인 + 폰 알림
        refresh_status(page)
        after = get_status(page)
        done_ok = bool(after and after.get("status") == "완료")
        log(f"  {'✓ 완료 인정' if done_ok else '⚠ 아직 미완료'} "
            f"({after.get('status') if after else '?'} {after.get('pct') if after else ''}%)")
        att = get_attendance(page, attend_url)
        xy = _fmt_xy(att)
        short = it["title"].replace("\n", " ").strip()[:40]
        notify(cfg, f"{'✅' if done_ok else '☑️'} {short} 시청완료"
                    + (f" — 출석 {xy}" if xy else ""))

        if limit is not None and processed >= limit:
            log(f"✅ limit={limit}편 시청 — 종료")
            return

    att = get_attendance(page, attend_url)
    log(f"✅ 전체 순회 완료 — {processed}편 시청, {skipped}개 건너뜀")
    notify(cfg, f"🏁 자동수강 종료 — {processed}편 신규 시청, 출석 {_fmt_xy(att) or '?'}")


def run_next_chain(page: Page, cfg: dict, limit: int | None, attend_url: str) -> None:
    """폴백: start_url부터 '다음' 버튼으로 체인 (모듈 목록 못 구할 때)."""
    page.goto(cfg["start_url"], wait_until="domcontentloaded")
    log(f"시작 URL 열림: {page.url}")
    processed = 0
    visited = 0
    while True:
        page.wait_for_timeout(2000)
        visited += 1
        title = ""
        try:
            title = page.title()
        except PWError:
            pass
        log(f"--- 항목 #{visited}: {title!r}  {page.url}")

        status = get_status(page)
        if status and status.get("status") == "완료":
            log("  ✓ 이미 완료 — 건너뜀")
        else:
            frame, count = find_video_frame(page, cfg["video_selector"])
            if frame is None:
                log("  영상 없음")
                if not cfg["skip_non_video"]:
                    return
            else:
                ok = play_to_end(page, cfg)
                if not ok:
                    log("  ! 재생/완료 실패 — 중단")
                    return
                processed += 1
                refresh_status(page)
                after = get_status(page)
                done_ok = bool(after and after.get("status") == "완료")
                att = get_attendance(page, attend_url)
                xy = _fmt_xy(att)
                notify(cfg, f"{'✅' if done_ok else '☑️'} {(title or '영상')[:40]} 시청완료"
                            + (f" — 출석 {xy}" if xy else ""))
                if limit is not None and processed >= limit:
                    log(f"✅ limit={limit}편 — 종료")
                    return

        if not go_next(page, cfg):
            att = get_attendance(page, attend_url)
            log(f"✅ 끝 — {processed}편 시청")
            notify(cfg, f"🏁 종료 — {processed}편 시청, 출석 {_fmt_xy(att) or '?'}")
            return


# ---------------------------------------------------------------------------
# 로그인 상태
# ---------------------------------------------------------------------------
def is_login_page(url: str) -> bool:
    u = url.lower()
    return ("xn-sso" in u) or ("login.php" in u) or ("/login" in u) or ("sso" in u)


def wait_for_login(page: Page, timeout_s: float = 300.0) -> bool:
    """로그인 페이지를 벗어날 때까지(=로그인 완료) 폴링. 완료 시 True."""
    log("⏳ Chrome 창에서 로그인하세요. 로그인 완료를 자동 감지합니다... (최대 5분)")
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        page.wait_for_timeout(2000)
        try:
            url = page.url
        except PWError:
            continue
        if not is_login_page(url):
            page.wait_for_timeout(2500)  # 쿠키/리다이렉트 안정화
            log(f"✓ 로그인 감지됨 → {page.url[:90]}")
            return True
    log("✗ 로그인 대기 시간 초과")
    return False


# ---------------------------------------------------------------------------
# 진입점
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="고려대 LMS 강의영상 자동 재생 매크로")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--url", default=None, help="시작 URL (config의 start_url 덮어씀)")
    ap.add_argument("--limit", type=int, default=None, help="재생할 영상 개수 제한 (검증용)")
    ap.add_argument("--login", action="store_true", help="로그인/세션 저장만 하고 종료")
    ap.add_argument("--inspect", action="store_true",
                    help="영상 재생 없이 페이지 구조(frame/video/다음버튼)만 진단")
    ap.add_argument("--probe", action="store_true",
                    help="재생버튼 클릭 후 video 로딩 과정을 시간순으로 관찰")
    ap.add_argument("--status", action="store_true",
                    help="현재 항목의 학습 진행 상태(완료/미완료)만 확인하고 종료")
    ap.add_argument("--attend", action="store_true",
                    help="출결현황/오프라인 출결 페이지 구조 진단(X/Y 소스 파악)")
    ap.add_argument("--modules", action="store_true",
                    help="모듈 페이지의 전체 항목(링크/완료표시) 덤프")
    args = ap.parse_args()

    cfg = load_config(Path(args.config))
    if args.url:
        cfg["start_url"] = args.url

    user_data_dir = cfg["user_data_dir"]
    Path(user_data_dir).mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        try:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                channel="chrome",
                headless=bool(cfg["headless"]),
                args=[
                    "--autoplay-policy=no-user-gesture-required",
                    # 백그라운드 탭이어도 재생이 멈추지 않게 throttling 방지
                    "--disable-background-timer-throttling",
                    "--disable-renderer-backgrounding",
                    "--disable-backgrounding-occluded-windows",
                ],
                viewport=None,
            )
        except PWError as e:
            log(f"Chrome 실행 실패: {e}")
            log("→ 'playwright install chromium' 후 config의 channel 관련 부분 확인 필요")
            return 1

        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        if args.login:
            page.goto(cfg["start_url"], wait_until="domcontentloaded")
            page.wait_for_timeout(2500)
            if is_login_page(page.url):
                ok = wait_for_login(page)
                if not ok:
                    ctx.close()
                    return 1
            else:
                log("이미 로그인된 상태입니다.")
            page.wait_for_timeout(1500)
            log("세션 저장됨. 종료합니다.")
            ctx.close()
            return 0

        # 로그인 상태 확인: 로그인 페이지로 튕기면 자동 대기
        page.goto(cfg["start_url"], wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        if is_login_page(page.url):
            if not wait_for_login(page):
                ctx.close()
                return 1
            # 로그인 후 원래 가려던 영상 페이지로 재이동
            page.goto(cfg["start_url"], wait_until="domcontentloaded")
            page.wait_for_timeout(2000)

        if args.status:
            try:
                page.goto(cfg["start_url"], wait_until="domcontentloaded")
                page.wait_for_timeout(3000)
                log(f"제목: {page.title()!r}")
                st = get_status(page)
                log(f"학습상태(갱신 전): {st}")
                refresh_status(page)
                st2 = get_status(page)
                log(f"학습상태(갱신 후): {st2}")
            finally:
                ctx.close()
            return 0

        if args.attend or args.modules:
            try:
                (modules_dump if args.modules else attend)(page, cfg)
            finally:
                ctx.close()
            return 0

        if args.inspect or args.probe:
            try:
                (probe if args.probe else inspect)(page, cfg)
            finally:
                log("진단 완료. 종료합니다.")
                ctx.close()
            return 0

        try:
            run(page, cfg, args.limit)
        except KeyboardInterrupt:
            log("사용자 중단(Ctrl+C)")
        finally:
            log("브라우저를 닫으려면 Enter (그대로 두려면 Ctrl+C) ↵")
            try:
                input()
                ctx.close()
            except (EOFError, KeyboardInterrupt):
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
