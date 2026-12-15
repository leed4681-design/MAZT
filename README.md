# MAZT — 외부 호스팅용 웹앱 패키지

책·LP·영화·문장을 모아 두는 밤의 거실, MAZT를 무료 웹 호스팅(Render + GitHub)에
올려서 쓰기 위한 독립 패키지입니다. 이 폴더 안의 파일만 있으면 그대로 배포됩니다.

## 들어 있는 것

| 파일 | 설명 |
|---|---|
| `index.html` | 앱 화면 전체 (한 파일, 외부 라이브러리 없음) |
| `app.py` | Flask 백엔드 — 화면 서빙 + 알라딘/iTunes/IMDb/다음/무신사 검색 + 표지·사진 |
| `requirements.txt` | flask, requests, gunicorn, pillow |
| `Procfile` | Render/Heroku 실행 명령 (`gunicorn app:app --bind 0.0.0.0:$PORT`) |
| `manifest.webmanifest` | 홈 화면 앱(PWA) 정보 |
| `apple-touch-icon.png` (180×180) | 아이폰 홈 화면 아이콘 |
| `icon-192.png` / `icon-512.png` / `icon-512-maskable.png` | 안드로이드·PWA 아이콘 |
| `bgm/` | 배경음악 48곡 (DJ Ee 1·2집 · TEXTure 1·2집 · Boku · YURI · BLUR · 재석) |
| `pet-corgi.png` / `pet-cat.png` | 거실 바닥 반려동물 오버레이 (864×1536 투명 PNG) |
| `entrance.png` | 현관문 — 앱을 열면 처음 보이는 화면 (864×1536) |
| `bedroom.png` / `kitchen.png` | 침실·주방 — 거실과 좌우로 넘겨 보는 두 방 (864×1536) |
| `grain.png`, `room-night.png`, `room-night-f.png`, `room-blur.jpg`, `window-mask.png`, `sky-mask.png` | 화면 재질·거실 배경 |
| `icon.png` | 원본 앱 아이콘(1254×1254, 위 아이콘들의 원본) |

## Render에 올리는 순서

1. 이 폴더 내용물을 그대로 GitHub 저장소에 올립니다. (`mazt-deploy` 폴더 자체가 아니라
   그 **안의 파일들**이 저장소 최상위에 오도록 — `app.py`, `index.html`, `bgm/` 이 바로 보이게)
2. Render → **New → Web Service** → 위 저장소 연결.
3. 설정값
   - **Language / Runtime**: `Python 3`
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `gunicorn app:app --bind 0.0.0.0:$PORT --workers 2 --timeout 60`
     (저장소에 `Procfile` 이 있으면 자동으로 이 값이 잡힙니다)
   - **Instance Type**: `Free`
4. 배포가 끝나면 `https://<서비스이름>.onrender.com` 으로 열립니다.

### 아이폰 홈 화면에 앱으로 추가
Safari로 사이트를 연 뒤 **공유 → 홈 화면에 추가**. 아이콘과 이름(MAZT)이 그대로 들어가고,
주소창 없이 전체 화면으로 열립니다.

## 알아 둘 점

- **기록은 브라우저(localStorage)에 저장됩니다.** 새 기기나 새 브라우저에서 열면
  샘플(절창 / 서른 즈음에 / 헤어질 결심)만 있는 깨끗한 상태로 시작합니다.
  다른 기기로 옮기려면 앱의 **설정 → MAZT.html 저장(기록 포함)** 으로 백업 파일을 만들어
  그 파일을 여는 방식이 가장 확실합니다.
- **사진첩에 올린 사진은 서버(`data/photos/`)에 저장됩니다.** Render 무료 플랜은 디스크가
  임시라서 재배포·재시작 때 사진이 사라집니다(잠들었다 깨는 것은 유지). 오래 남길 사진은
  기기에도 같이 두세요. `data/` 는 `.gitignore` 에 있어 저장소에는 안 올라갑니다.
- **무료 플랜은 15분쯤 안 쓰면 잠듭니다.** 그 뒤 첫 접속은 30~60초 걸릴 수 있고, 그다음부터는
  정상 속도입니다.
- 검색(책·LP·영화·옷)은 서버가 알라딘·iTunes·IMDb·다음·무신사를 대신 조회합니다. 해외 IP에서 알라딘 응답이
  느리거나 막히면 잠시 뒤 다시 시도하면 됩니다(같은 검색어는 사흘 캐시).

## 로컬에서 확인하기

```bash
pip install -r requirements.txt
python3 app.py            # http://127.0.0.1:8000
# 또는
gunicorn app:app --bind 0.0.0.0:8000 --workers 2 --timeout 60
```
