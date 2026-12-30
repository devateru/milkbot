# 밀크봇 maimai 운영 가이드

## 명령어

- `/곡검색 곡:OV3RCLOCK 난이도:MASTER` — 원제, 등록된 별명, 연동 시 한국어 번역을 검색한다. 자동완성에서 DX, ST, UTAGE를 구분하며 직접 입력은 한 채보 유형으로 확정될 때만 처리한다. 난이도 기본값은 MASTER다. Re:MASTER가 없으면 MASTER로 안내한다. UTAGE는 해당 특수 채보를 선택한다.
- `/랜덤선곡` — 국제판 MASTER, Re:MASTER 중 하나를 뽑는다. `옵션:True`면 본인 전용 필터를 연다. 장르, 유형, 난이도, 신곡/구곡, 상수 범위를 팝업에서 지정한다. 제출하면 개인 확인 화면에서 버전과 2P를 추가하고 프리셋을 저장할 수 있다. 다음 팝업에서 저장값을 불러온다. 다시 뽑기는 같은 후보를 이용한다.
- [레이팅계산 및 딱코계산](rating.md) — 단곡 레이팅 역산과 개인별 목표 조합을 제공한다.
- `/달성률분포` — 상수 범위(예 `13.9~14.2`), 최소·최대 레이팅, 목표 등급, 신곡/구곡을 입력한다. 개인 연동 없이 직접 입력할 수 있다. `옵션:False`는 연동 정보로 바로 조회한다. 10채보 단위로 이동한다. 상위 15개 이미지는 현재 페이지와 관계없이 전체 정렬 순서의 첫 15개를 사용한다. 전체 이미지와 평균선 기준은 같다. 개인 체크와 목록은 실행자에게만 보인다. [근사 방식](distribution.md)
- `/마이시프트 연동` — 링크에서 인증하고 브라우저에 표시된 일회용 확인 번호를 본인 명령 창에 입력한다. 유효 시간은 10분이다. 링크, 확인 번호, 토큰을 공유하지 않는다.
- `/마이시프트 기록` — 레이팅과 동기화 시각, B35/B15 텍스트 파일을 받는다. `곡:OV3RCLOCK`을 추가하면 해당 곡 기록을 검색한다.
- `/마이시프트 해제` — 저장된 연동 정보와 개인 기록을 삭제하고 토큰 폐기를 요청한다. 폐기에 실패하면 마이시프트 설정에서도 앱 권한을 해제한다.

별명 추가는 곡 검색 버튼에서만 제공한다. 별명은 정규화 후 중복을 차단하며, 1~40자 안에 문자 또는 숫자가 필요하다. 등록 즉시 검색에 반영하고 BOT_DEVELOPER_ID로 지정한 관리자의 DM에 통지한다. 등록 내역과 수정·제거 이력은 각각 aliases, history에 남는다. DM 수신을 허용해야 한다. 기존 수동 JSON은 `[{"title":"곡명","aliases":["약칭"]}]` 형식으로 읽는다. 최초 배포본은 수집된 항목을 걷어낸 빈 배열이다.

## 설치와 OAuth

Discord 앱의 공개 설명에 SEGA와 관계없는 비공식 봇임을 명시한다. 개별 결과에는 데이터 출처를 표시한다. [maishift 가이드](https://maimai.shiftpsh.com/developers), [OpenAPI](https://maimai.shiftpsh.com/api/v1/openapi.json), [개발자 약관](https://maimai.shiftpsh.com/developer-terms)을 확인한다. 비상업적 용도에만 사용한다.

1. 플레이 기록을 동기화한 개발자 계정의 공개 프로필에서 설정 → 개발자 → 앱 등록을 진행한다. 앱 용도에 개인 기록 조회, 달성률 비교, 레이팅과 목표 조합 계산, 저장·삭제 방식을 명시한다.
2. 서버 `.env`에 MAISHIFT_API_KEY를 추가한다. 이 키만 있어도 국제판 곡과 공용 통계를 사용할 수 있다. 키가 없으면 arcade-songs 국제판과 mai-notes 링크만 갱신한다. 마이시프트 전용 통계와 번역을 생성하지 않는다.
3. OAuth에는 MAISHIFT_CLIENT_ID, MAISHIFT_REDIRECT_URI, MAISHIFT_TOKEN_KEY까지 필요하다. 토큰 키는 서버에서 `.venv/bin/python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`로 한 번 생성해 비공개로 보관한다. 기존 키를 바꾸면 저장 정보를 복호화할 수 없다. 환경 파일은 권한 600으로 제한한다.
4. 등록한 HTTPS 콜백 URI(예 `https://bot.example.org/maishift/callback`)와 환경 변수 값을 일치시킨다. 쿼리 없는 전용 경로를 지정한다. TLS 프록시에서 해당 경로만 같은 경로의 `127.0.0.1:8765`로 전달한다. 콜백 경로의 액세스 로그, 쿼리 기록, 캐싱을 끈다. 외부 포트는 봇에서 직접 열지 않는다.
5. 서버에서 `.venv/bin/python maimai_db.py`를 실행하고 환경 변경 후 서비스를 재시작한다. 인증은 Authorization Code + PKCE S256, 일회용 state, Discord 사용자와 브라우저 번호 확인을 거친다. 자동 포함되는 profile 외에 records, offline.access만 요청한다. 개인별 토큰 회전은 직렬화한다. 장기 미사용 또는 권한 만료 시 해제 후 다시 연결한다.

## 데이터와 갱신

- `/곡db갱신`은 BOT_DEVELOPER_ID 사용자만 실행할 수 있다. 실행 상태와 결과는 본인에게만 보인다. 자동 갱신, CLI와 같은 잠금을 사용하며 갱신 직후 검색 목록을 다시 읽는다.
- 추가된 곡과 채보는 이전에 없던 ID와 채보 키(곡 ID, 유형, 난이도)로 센다. 수정된 곡 정보는 전후에 모두 존재하는 곡 중 곡 정보, 매핑, 채보 내용이나 구성이 바뀐 곡 수다. 여러 항목이 바뀌어도 한 곡으로 센다. 마이시프트 매핑은 국제판 채보 ID가 있는 채보 수다.

- 봇과 같은 작업 디렉터리에서 `python -m pip install -r requirements.txt` 후 `python maimai_db.py`로 수동 갱신한다. 봇은 시작 시 SQLite를 만들고 마지막 갱신 시각을 매분 확인한다. 외부 CLI 갱신도 자동 반영한다. 주기와 TTL은 [.env.example](../.env.example)의 초 단위 설정을 사용한다.
- `data/maimai.sqlite3`의 스키마 버전은 PRAGMA user_version=1이다. 갱신 전 기존 DB를 SQLite backup으로 같은 경로의 .bak에 복사한다. 별도 .lock DB의 쓰기 잠금으로 동시 갱신을 차단한다. 빈 응답 또는 이전 곡·채보 수보다 10% 넘게 감소한 응답은 중단한다. 곡·채보와 매핑 이슈를 한 트랜잭션으로 갱신하고 별명, 이력, 프리셋, 마지막 통지 커밋은 유지한다. 복원이 필요하면 먼저 서비스를 멈추고 현 DB를 따로 보전한 뒤 .bak을 검사한다. 백업 시각 이후의 사용자 입력과 통지 상태를 확인한다.
- `data/maishift-users.sqlite3`는 별도 권한 600이며 토큰과 개인 기록을 Fernet으로 암호화한다. 공개 곡 DB 백업에는 포함하지 않는다. 기존 maishift.sqlite3의 공개 프로필·구독은 OAuth 소유권 증명으로 쓸 수 없어 그대로 보존한다.
- 기본 자료는 [arcade-songs](https://arcade-songs.zetaraku.dev/maimai/)의 국제판 오버라이드다. `GET /api/v1/songs?region=intl`의 곡 ID는 STANDARD와 DX가 다르다. 정규화한 제목·아티스트·유형과 기존 ID를 대조하고 난이도별로 chartId를 연결한다. 같은 이름이 겹치거나 모호하면 링크를 생략한다. 연결된 채보는 마이시프트 상수, 난이도, 버전, 번역을 우선한다. maishift 산정값과 추정 상수는 ?로 표시한다. 신곡은 국제판 최신 본편과 대응 PLUS로 구분한다. API 키가 없으면 CiRCLE 및 CiRCLE PLUS를 사용한다. 다음 본편이 국제판에 출시되면 VERSIONS와 기본 그룹을 확인한다.
- UTAGE는 현재 마이시프트 곡 API 유형에 없으므로 arcade-songs만 사용한다. [mai-notes 공개 목록](https://mai-notes.com/data/manifest.json)에서 채보 보유 여부, 유형, 난이도, 노트 수와 UUID를 검증한다. 채보 원문과 음원은 요청하지 않는다. 결과에는 mai-notes 버튼이 없다. 채보영상은 기존 채보별 YouTube 검색 링크다. 특정 영상 존재를 보장하지 않는다.
- 매핑 검토는 `SELECT source, id, reason FROM issues ORDER BY source, id;`로 한다. `sheets`에서 song, kind, diff, shift_song, chart, notes_url을 확인할 수 있다.
- 앱 전체 예산 120단위, 초당 2단위 회복을 기준으로 CLI와 봇이 SQLite에서 비용을 공유한다. 버스트는 100단위, 프로세스별 동시 요청은 3개로 제한한다. 동일 캐시 키를 직렬화하고 429의 Retry-After와 지수 백오프를 따른다. GET은 최대 3회 시도한다. 사용 여부가 불명확한 인가 코드나 회전 토큰은 통신 장애 직후 자동 재전송하지 않는다. 통신 장애 시 이전 공용 캐시와 최대 24시간 이내 개인 캐시를 사용한다.
- `python -m unittest discover -s tests`로 검사한다. `python preview_maimai.py`는 갱신된 DB를 이용해 previews/v4/에 17개 PNG를 쓴다. `--refresh`를 추가하면 임시 DB 사본에 실제 수동 갱신을 실행해 결과 이미지도 만든다. Discord UI는 객체 미리보기다. 통계와 개인 기록은 테스트 데이터다. 운영과 같은 CJK 폰트는 NotoSansCJK-Regular.ttc와 NotoSansCJK-Bold.ttc가 있는 디렉터리를 MAIMAI_FONTS로 지정한다.

## 2026-10-21 시행 개발자 약관 점검

- 활성 코드에서 마이시프트 데이터는 공식 v1 API와 OAuth로만 받는다. 페이지는 사용자에게 링크한다. 기존 구독 DB에는 새 권한을 부여하거나 과거 프로필을 재조회하는 작업이 없다. 계정 소유권은 OAuth로 다시 확인한다. 운영자는 실제 앱 목적, 동의 문구, 프록시 로그 제외와 별도 백업 정책도 확인한다.
- 앱 등록 목적 안에서만 이용한다. 연결 해제 시 로컬 암호문을 지우고 토큰 폐기를 요청한다. invalid_token, invalid_grant가 반환돼도 계정 행을 지운다. 통신 오류나 앱 키 오류만으로는 지우지 않는다. 시간별 정리에서 24시간 이상 된 성과 캐시를 비우며, 휴면 연동은 하루 간격으로 토큰 갱신 또는 본인 조회로 확인한다. 철회 반영은 API가 거부를 반환할 때이며 장애 중에는 지연될 수 있다.
- 임베드는 마이시프트가 제공한 jacketUrl을 그대로 연결한다. PNG는 해당 URL을 사용하지 않는다. 독립적으로 재사용 허가를 확인한 arcade-songs의 imageName 파일명만 MAIMAI_ALLOWED_COVERS에 쉼표로 구분해 등록한다. 기본은 자체 레코드 아이콘이다. 배경은 저장소의 bgtemp.png를 비율 유지 중앙 크롭한다.
- 봇 기능은 무료로 제공하며 통계 숨김을 존중한다. 비공개 수치를 다른 구간에서 차감하여 복원하지 않는다. API 키나 개인 기록을 미리보기 데이터로 사용하지 않는다.
