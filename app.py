import os
import re
import time
import urllib.request
import xml.etree.ElementTree as ET

import streamlit as st
from google import genai
from google.genai import types

# ===================== 설정 =====================
CHANNEL_ID = "UChlv4GSd7OQl3js-jkLOnFA"  # 삼프로TV 3PROTV 채널 ID
# 앞의 모델이 혼잡하면 다음 모델로 자동으로 넘어갑니다. 모델 이름 오류가 나면 최신 flash 이름으로 변경
MODELS = ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash"]
# ================================================

st.set_page_config(page_title="삼프로TV 설명기", page_icon="📺", layout="centered")
st.title("📺 삼프로TV 영상 설명기")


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


@st.cache_data(show_spinner=False)
def explain_video(_api_key, video_id, detail):
    """Gemini에 유튜브 주소를 직접 넘겨 영상(음성 포함)을 분석시킵니다."""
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

    contents = types.Content(
        parts=[
            types.Part(file_data=types.FileData(file_uri=url)),
            types.Part(text=prompt),
        ]
    )

    last_error = None
    for model in MODELS:
        for attempt in range(2):
            try:
                response = client.models.generate_content(model=model, contents=contents)
                return response.text
            except Exception as e:
                last_error = e
                msg = str(e)
                busy = any(k in msg for k in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED"))
                if busy and attempt == 0:
                    time.sleep(4)  # 잠깐 쉬고 같은 모델로 한 번 더
                    continue
                break  # 다음 모델로
    raise last_error


def run_explain(video_id, detail):
    try:
        with st.spinner("영상을 분석하는 중... (긴 영상은 몇 분 걸릴 수 있어요)"):
            result = explain_video(api_key, video_id, detail)
        st.markdown(result)
    except Exception as e:
        st.error(f"설명을 만들지 못했습니다: {e}")


detail = st.radio("설명 길이", ["짧게", "자세히"], horizontal=True)

# ---------- 최신 영상 목록 ----------
try:
    videos = get_videos()
except Exception as e:
    videos = []
    st.warning(f"영상 목록을 불러오지 못했습니다 ({e}). 아래에서 영상 주소를 직접 넣어 쓸 수 있어요.")

if videos:
    labels = [f"[{v['date'][5:]}] {v['title']}" for v in videos]
    idx = st.selectbox("영상을 선택하세요", range(len(videos)), format_func=lambda i: labels[i])
    selected = videos[idx]
    st.video(f"https://www.youtube.com/watch?v={selected['id']}")
    if st.button("이 영상 설명해 줘", type="primary"):
        run_explain(selected["id"], detail)

# ---------- 주소 직접 입력 (목록에 없는 영상용) ----------
with st.expander("다른 영상 주소로 직접 설명받기"):
    link = st.text_input("유튜브 영상 주소")
    if st.button("이 주소로 설명해 줘"):
        m = re.search(r"(?:v=|youtu\.be/|/live/|/shorts/)([\w-]{11})", link)
        if m:
            run_explain(m.group(1), detail)
        else:
            st.error("유튜브 영상 주소를 찾지 못했습니다.")
