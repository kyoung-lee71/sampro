import os
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import streamlit as st
from google import genai
from google.genai import types

try:  # 자막 가져오기용 (설치가 안 되어 있어도 앱은 동작합니다)
    from youtube_transcript_api import YouTubeTranscriptApi
except Exception:
    YouTubeTranscriptApi = None

# ===================== 설정 =====================
CHANNEL_ID = "UChlv4GSd7OQl3js-jkLOnFA"  # 삼프로TV 3PROTV 채널 ID

# 꼼꼼하게: 앞의 모델이 혼잡하면 다음 모델로 자동 전환
MODELS_CAREFUL = ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash"]
# 빠르게: 가벼운 모델 먼저 (이름이 없으면 자동으로 다음 모델로 넘어감)
MODELS_FAST = ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.7-flash"]
FAST_FPS = 0.05  # 빠르게 모드: 20초에 화면 1장만 확인 (사실상 음성 위주)

# --- 사용량 표시용 ---
# 하루 토큰 한도: 구글이 문서에 일괄 숫자를 공개하지 않습니다.
# aistudio.google.com/rate-limit 에서 내 한도를 확인해 숫자를 넣으면 비율이 표시됩니다. (0이면 비율 생략)
DAILY_TOKEN_LIMIT = 0
FREE_YOUTUBE_HOURS = 8  # 무료 사용자의 하루 유튜브 영상 분석 한도(시간) - 구글 문서 기준
# ================================================

PACIFIC = ZoneInfo("America/Los_Angeles")  # 구글 하루 한도는 미국 태평양 시간 자정에 리셋
KST = ZoneInfo("Asia/Seoul")

st.set_page_config(page_title="유튜브 영상 설명기", page_icon="📺", layout="centered")
st.title("📺 유튜브 영상 설명기")


def get_secret(name):
    """Streamlit 비밀 설정(또는 환경변수)에서 값을 읽습니다."""
    try:
        value = st.secrets[name]
    except Exception:
        value = os.environ.get(name, "")
    return str(value).strip()


# ---------- 비밀번호 (APP_PASSWORD를 설정했을 때만 작동) ----------
password = get_secret("APP_PASSWORD")
if password and not st.session_state.get("ok"):
    typed = st.text_input("비밀번호", type="password")
    if typed and typed == password:
        st.session_state["ok"] = True
        st.rerun()
    elif typed:
        st.error("비밀번호가 틀렸습니다.")
    st.stop()

api_key = get_secret("GEMINI_API_KEY")
if not api_key:
    st.error("GEMINI_API_KEY가 설정되지 않았습니다. Streamlit 앱 설정의 Secrets에 추가해 주세요.")
    st.stop()

usage_box = st.container()  # 사용량 표시 자리 (맨 아래에서 채웁니다)


# ====================== 사용량 집계 ======================
@st.cache_resource
def get_tally():
    """서버 메모리에 오늘 사용량을 모아 둡니다. (앱이 재시작되면 0부터 다시 시작)"""
    return {"day": None, "tokens": 0, "video_sec": 0.0, "calls": 0}


def add_usage(usage, count_video):
    t = get_tally()
    today = datetime.now(PACIFIC).date()
    if t["day"] != today:  # 태평양 시간 기준 날짜가 바뀌면 오늘 집계를 0으로
        t["day"] = today
        t["tokens"] = 0
        t["video_sec"] = 0.0
    t["tokens"] += usage["total"]
    if count_video:
        t["video_sec"] += usage["audio_sec"]
    t["calls"] += 1  # 실제로 구글에 요청한 횟수 (저장된 결과 재사용 여부 판별용)


def read_usage(response):
    """응답에서 토큰 사용량을 읽습니다."""
    out = {"in": 0, "out": 0, "total": 0, "audio_sec": 0.0}
    u = getattr(response, "usage_metadata", None)
    if not u:
        return out
    out["in"] = u.prompt_token_count or 0
    out["out"] = (u.candidates_token_count or 0) + (getattr(u, "thoughts_token_count", 0) or 0)
    out["total"] = u.total_token_count or (out["in"] + out["out"])
    for d in getattr(u, "prompt_tokens_details", None) or []:
        if "AUDIO" in str(d.modality).upper():
            out["audio_sec"] += (d.token_count or 0) / 25  # 소리는 초당 25토큰
    return out


def time_to_reset():
    """다음 태평양 시간 자정까지 남은 시간과, 그 순간의 한국 시각."""
    now = datetime.now(PACIFIC)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    remain = nxt.astimezone(timezone.utc) - now.astimezone(timezone.utc)
    return remain, nxt.astimezone(KST)


def fmt_remain(remain):
    minutes = int(remain.total_seconds() // 60)
    return f"{minutes // 60}시간 {minutes % 60}분"


def render_usage(box):
    t = get_tally()
    today = datetime.now(PACIFIC).date()
    tokens_today = t["tokens"] if t["day"] == today else 0
    video_sec = t["video_sec"] if t["day"] == today else 0.0
    remain, reset_kst = time_to_reset()
    last = st.session_state.get("last")

    with box:
        with st.expander(f"📊 Gemini 사용량 · 리셋까지 {fmt_remain(remain)}", expanded=bool(last)):
            if last and last["cached"]:
                st.caption("방금 결과는 저장된 결과를 다시 보여준 것이라 토큰을 쓰지 않았어요.")
            elif last:
                u = last["usage"]
                c1, c2, c3 = st.columns(3)
                c1.metric("입력 토큰", f"{u['in']:,}")
                c2.metric("출력 토큰", f"{u['out']:,}")
                c3.metric("이번 합계", f"{u['total']:,}")
            else:
                st.caption("아직 분석 기록이 없어요.")

            st.write(f"오늘 누적 토큰 (이 앱 기준): **{tokens_today:,}**")
            if DAILY_TOKEN_LIMIT > 0:
                ratio = tokens_today / DAILY_TOKEN_LIMIT
                st.progress(
                    min(ratio, 1.0),
                    text=f"토큰 {ratio * 100:.1f}% 사용 ({tokens_today:,} / {DAILY_TOKEN_LIMIT:,})",
                )
            else:
                st.caption(
                    "토큰 한도 비율을 보려면 aistudio.google.com/rate-limit 에서 "
                    "내 한도를 확인해 app.py의 DAILY_TOKEN_LIMIT에 숫자를 넣어 주세요."
                )

            hours = video_sec / 3600
            vratio = hours / FREE_YOUTUBE_HOURS
            st.progress(
                min(vratio, 1.0),
                text=f"영상 분석 {hours:.2f}시간 / 하루 {FREE_YOUTUBE_HOURS}시간 ({vratio * 100:.1f}%)",
            )
            st.caption(
                f"하루 한도는 미국 태평양 시간 자정(한국시간 {reset_kst:%m월 %d일 %H:%M})에 "
                f"리셋됩니다. 남은 시간: {fmt_remain(remain)}\n\n"
                "이 숫자는 이 앱에서 쓴 양만 센 추정치입니다(앱이 재시작되면 0으로 돌아가요). "
                "정확한 사용량은 aistudio.google.com/rate-limit 에서 확인하세요."
            )


# ====================== 영상 목록 / 분석 ======================
@st.cache_data(ttl=600, show_spinner=False)
def get_videos():
    """유튜브 RSS로 최신 영상 제목/ID를 가져옵니다 (최신 약 15개)."""
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL_ID}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        root = ET.fromstring(r.read())
    ns = {
        "a": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
    }
    videos = []
    for e in root.findall("a:entry", ns):
        videos.append(
            {
                "id": e.find("yt:videoId", ns).text,
                "title": e.find("a:title", ns).text,
                "date": e.find("a:published", ns).text[:10],
            }
        )
    return videos


def get_transcript(video_id, minutes):
    """유튜브 자막(자동 생성 포함)을 글자로 가져옵니다. 실패하면 None."""
    if YouTubeTranscriptApi is None:
        return None
    try:
        items = []  # (시작초, 글자)
        try:
            fetched = YouTubeTranscriptApi().fetch(video_id, languages=["ko", "en"])
            items = [(s.start, s.text) for s in fetched]
        except AttributeError:  # 옛 버전 라이브러리
            data = YouTubeTranscriptApi.get_transcript(video_id, languages=["ko", "en"])
            items = [(d["start"], d["text"]) for d in data]
        if minutes:
            items = [(t, x) for t, x in items if t < minutes * 60]
        text = " ".join(x for _, x in items).strip()
        return text if len(text) > 200 else None
    except Exception:
        return None


def is_busy(error):
    msg = str(error)
    return any(k in msg for k in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED"))


def call_model(client, model, url, prompt, optimized, minutes, transcript):
    """모델 한 번 호출. (설명 글, 토큰 사용량)을 돌려줍니다."""
    if transcript:
        parts = [
            types.Part(
                text=prompt
                + "\n\n아래는 영상의 자막입니다. 자동 생성이라 오타가 있을 수 있고 화자 구분이 없으니, "
                "문맥으로 화자를 추정하되 불확실하면 '화자 미상'으로 표시하세요.\n\n"
                + transcript
            )
        ]
    else:
        meta = {}
        if optimized:
            meta["fps"] = FAST_FPS
        if minutes:
            meta["start_offset"] = "0s"
            meta["end_offset"] = f"{int(minutes) * 60}s"
        video_part = types.Part(
            file_data=types.FileData(file_uri=url),
            video_metadata=types.VideoMetadata(**meta) if meta else None,
        )
        parts = [video_part, types.Part(text=prompt)]

    config = None
    if optimized:
        config = types.GenerateContentConfig(
            thinking_config=types.ThinkingConfig(thinking_level="low")
        )
    response = client.models.generate_content(
        model=model, contents=types.Content(parts=parts), config=config
    )
    return response.text, read_usage(response)


def run_models(client, models, modes, url, prompt, minutes, transcript):
    last_error = None
    for model in models:
        busy_here = False
        for optimized in modes:
            for attempt in range(2):
                try:
                    return call_model(client, model, url, prompt, optimized, minutes, transcript)
                except Exception as e:
                    last_error = e
                    if is_busy(e):
                        busy_here = True
                        if attempt == 0:
                            time.sleep(4)  # 잠깐 쉬고 같은 설정으로 한 번 더
                            continue
                    break
            if busy_here:
                break  # 혼잡하면 같은 모델을 더 두드리지 않고 다음 모델로
    raise last_error


@st.cache_data(show_spinner=False)
def explain_video(_api_key, video_id, detail, speed, minutes):
    """(설명 글, 분석 방식, 토큰 사용량)을 돌려줍니다. 이 함수는 저장된 결과가 없을 때만 실행됩니다."""
    client = genai.Client(api_key=_api_key)
    url = f"https://www.youtube.com/watch?v={video_id}"

    if detail == "짧게":
        prompt = (
            "이 유튜브 영상의 내용을 한국어로 10줄 이내로 요약해 주세요.\n"
            "단, 출연자의 핵심 주장과 그렇게 말한 의도는 반드시 포함하세요.\n"
            "영상에서 실제로 말한 내용만 쓰고 추측하지 마세요."
        )
    else:
        prompt = (
            "이 유튜브 영상의 내용을 한국어로 매우 자세하게 정리해 주세요.\n"
            "가장 중요한 목표는 출연자의 발언 의도가 독자에게 잘 전달되는 것입니다.\n"
            "분량 제한은 없습니다. 영상이 길수록 더 길게 쓰고, 중요한 발언을 생략하지 마세요.\n\n"
            "형식:\n"
            "1) 영상 개요: 주제, 출연자(알 수 있으면 이름·직함·역할), 전체 분위기\n"
            "2) 시간 흐름에 따른 주제별 상세 정리. 주제마다 소제목을 달고 아래 세 가지를 씁니다.\n"
            "   - 무엇을 말했는가: 누가 어떤 주장을 했는지, 구체적인 수치·종목·사례 포함\n"
            "   - 왜 그렇게 말했는가: 근거와 논리의 흐름\n"
            "   - 발언의 의도와 뉘앙스: 경고, 낙관, 반박, 조언, 우려, 농담 등\n"
            "3) 출연자 간 의견 차이, 주고받은 질문과 답변\n"
            "4) 영상 전체의 결론과, 출연자가 시청자에게 전하고 싶은 핵심 메시지\n"
            "5) 언급된 종목·지표·수치 정리 (표)\n\n"
            "규칙:\n"
            "- 출연자가 직접 말한 내용과 당신의 해석을 구분하세요. 의도에 대한 해석은 '~로 보입니다'처럼 표시하세요.\n"
            "- 영상에 없는 내용을 추가하거나 추측하지 마세요.\n"
            "- 당신 자신의 투자 의견은 덧붙이지 마세요."
        )

    if speed == "꼼꼼하게":
        text, usage = run_models(client, MODELS_CAREFUL, [False], url, prompt, minutes, None)
        add_usage(usage, count_video=True)
        return text, "영상 전체 분석", usage

    # 빠르게: 자막이 있으면 글자만으로, 없으면 음성 위주로 분석
    transcript = get_transcript(video_id, minutes)
    if transcript:
        try:
            text, usage = run_models(
                client, MODELS_FAST, [True, False], url, prompt, minutes, transcript
            )
            add_usage(usage, count_video=False)  # 글자만 보냈으니 영상 시간은 세지 않음
            return text, "자막 글자 기반 (가장 빠름)", usage
        except Exception:
            pass  # 자막 방식이 실패하면 아래 음성 위주 분석으로
    text, usage = run_models(client, MODELS_FAST, [True, False], url, prompt, minutes, None)
    add_usage(usage, count_video=True)
    return text, "음성 위주 영상 분석", usage


def run_explain(video_id, detail, speed, minutes):
    try:
        calls_before = get_tally()["calls"]
        with st.spinner("분석하는 중... (긴 영상은 몇 분 걸릴 수 있어요)"):
            text, source, usage = explain_video(api_key, video_id, detail, speed, minutes)
        cached = get_tally()["calls"] == calls_before  # 요청 횟수가 안 늘었으면 저장된 결과
        st.session_state["last"] = {"usage": usage, "cached": cached}
        st.caption(f"분석 방식: {source}")
        st.markdown(text)
    except Exception as e:
        st.error(f"설명을 만들지 못했습니다: {e}")


col1, col2 = st.columns(2)
with col1:
    detail = st.radio("설명 길이", ["짧게", "자세히"], index=1, horizontal=True)
with col2:
    speed = st.radio("분석 속도", ["빠르게", "꼼꼼하게"], horizontal=True)
st.caption("빠르게: 자막이 있으면 글자로, 없으면 음성 위주로 분석 / 꼼꼼하게: 화면까지 전부 분석")
minutes = st.number_input(
    "앞에서 몇 분까지만 분석할까요? (0이면 전체)", min_value=0, max_value=600, value=0, step=5
)

# ---------- 최신 영상 목록 ----------
try:
    videos = get_videos()
except Exception as e:
    videos = []
    st.warning(f"영상 목록을 불러오지 못했습니다 ({e}). 아래에서 영상 주소를 직접 넣어 쓸 수 있어요.")

if videos:
    labels = [f"[{v['date'][5:]}] {v['title']}" for v in videos]
    idx = st.selectbox("삼프로TV 최신 영상", range(len(videos)), format_func=lambda i: labels[i])
    selected = videos[idx]
    st.video(f"https://www.youtube.com/watch?v={selected['id']}")
    if st.button("이 영상 설명해 줘", type="primary"):
        run_explain(selected["id"], detail, speed, int(minutes))

# ---------- 아무 유튜브 영상 주소 직접 입력 ----------
with st.expander("다른 유튜브 영상 주소로 설명받기", expanded=not videos):
    link = st.text_input("유튜브 영상 주소 (공개 영상만 가능)")
    if st.button("이 주소로 설명해 줘"):
        m = re.search(r"(?:v=|youtu\.be/|/live/|/shorts/)([\w-]{11})", link)
        if m:
            run_explain(m.group(1), detail, speed, int(minutes))
        else:
            st.error("유튜브 영상 주소를 찾지 못했습니다.")

# ---------- 사용량 표시 (분석이 끝난 뒤의 최신 숫자로 맨 위 자리에 그림) ----------
render_usage(usage_box)
