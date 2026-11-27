import os
import re
import time
import urllib.request
import xml.etree.ElementTree as ET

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
# ================================================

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
    """모델 한 번 호출. transcript가 있으면 글자만, 없으면 영상(음성)을 분석합니다."""
    if transcript:
        parts = [
            types.Part(
                text=prompt
                + "\n\n아래는 영상의 자막(자동 생성이라 오타가 있을 수 있음)입니다.\n\n"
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
    return response.text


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
    """(설명 글, 분석 방식) 을 돌려줍니다."""
    client = genai.Client(api_key=_api_key)
    url = f"https://www.youtube.com/watch?v={video_id}"

    if detail == "짧게":
        guide = "전체를 10줄 이내로 짧게 정리해 주세요."
    else:
        guide = "주제별로 나누어 자세히 정리해 주세요."

    prompt = (
        "이 유튜브 영상의 내용을 한국어로 설명해 주세요.\n"
        f"{guide}\n"
        "형식:\n"
        "1) 한 줄 요약\n"
        "2) 핵심 내용 (불릿)\n"
        "3) 언급된 종목, 지표, 수치가 있으면 정리\n"
        "영상에서 실제로 말한 내용만 쓰고, 확실하지 않은 것은 추측하지 마세요."
    )

    if speed == "꼼꼼하게":
        text = run_models(client, MODELS_CAREFUL, [False], url, prompt, minutes, None)
        return text, "영상 전체 분석"

    # 빠르게: 자막이 있으면 글자만으로, 없으면 음성 위주로 분석
    transcript = get_transcript(video_id, minutes)
    if transcript:
        try:
            text = run_models(client, MODELS_FAST, [True, False], url, prompt, minutes, transcript)
            return text, "자막 글자 기반 (가장 빠름)"
        except Exception:
            pass  # 자막 방식이 실패하면 아래 음성 위주 분석으로
    text = run_models(client, MODELS_FAST, [True, False], url, prompt, minutes, None)
    return text, "음성 위주 영상 분석"


def run_explain(video_id, detail, speed, minutes):
    try:
        with st.spinner("분석하는 중... (긴 영상은 몇 분 걸릴 수 있어요)"):
            text, source = explain_video(api_key, video_id, detail, speed, minutes)
        st.caption(f"분석 방식: {source}")
        st.markdown(text)
    except Exception as e:
        st.error(f"설명을 만들지 못했습니다: {e}")


col1, col2 = st.columns(2)
with col1:
    detail = st.radio("설명 길이", ["짧게", "자세히"], horizontal=True)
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
