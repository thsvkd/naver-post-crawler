# 핸드오프 — 배포본 웹뷰 로그인이 끝나지 않는 결함 (v0.1.2 회귀)

> 버그 수정(R0=bug) 기록. 재현 → 원인 → 회귀 테스트 → 수정의 근거를 남긴다.
> `covers: helper-exit/Test-N` 태그는 이 문서 §4의 번호다.

## 1. 증상

Windows 사용자 제보: "네이버 로그인이 안 되고, `Naver Blog Backup` 창에 흰 화면만 떠 있다."

## 2. 재현 (thsvkd-win, Windows 11 26200, WebView2 151.0.4129.72)

v0.1.2 릴리스의 `NaverPostCrawler-win-Setup.exe`를 설치하고, 대화형 세션(세션 1)에서 앱을
띄워 고급 옵션의 '네이버 로그인'을 클릭했다. 창 목록은 win32 `EnumWindows`로 관찰했다 —
Flutter 창은 화면 캡처(BitBlt/PrintWindow)로는 내용이 잡히지 않아 스크린샷으로는 판정할 수
없다(빈 창과 정상 창이 똑같이 흰색으로 찍힌다. 조사 중 이 함정에 한 번 빠졌다).

```
helper-up  procs=[59224,60064]
           [60064|WindowsForms10...|네이버 로그인]
           [60064|FLUTTER_RUNNER_WIN32_WINDOW|Naver Blog Backup]   <- 빈 흰 창
           [59224|FLUTTER_RUNNER_WIN32_WINDOW|네이버 블로그/카페 백업]
(로그인 창을 닫음)
t=+3s  ~ t=+30s  procs=[59224,60064]
           [60064|FLUTTER_RUNNER_WIN32_WINDOW|Naver Blog Backup]   <- 그대로 남아 있다
```

메인 앱 창의 제목은 파이썬이 세우는 `네이버 블로그/카페 백업`이고, 사용자가 말한
`Naver Blog Backup`은 **러너 기본 제목**이다. 즉 제보의 흰 창은 메인 창이 아니라 로그인
헬퍼가 만든 껍데기 창이다.

## 3. 원인 (세 겹)

셋 다 "배포본 헬퍼는 앱 실행 파일 **자신**을 재실행한다"(`cookie_login._helper_command`)는
구조에서 나온다. 그러면 자식도 Flutter 러너를 갖고, 그 러너가 프로세스의 주인이 된다.

1. **헬퍼가 프로세스를 끝내지 못한다.** `gui.main()`이 `raise SystemExit(run_helper())`로
   끝냈다. `flet build` 배포본에서 파이썬은 러너 프로세스에 임베드된 **한 스레드**라,
   인터프리터가 끝나도 러너의 메인 스레드가 메시지 루프를 계속 돌려 프로세스가 살아남는다.
   부모는 `subprocess.run`으로 **자식의 종료**를 기다리므로(`login_and_capture`), 쿠키를
   제대로 수거해도 상한(300+30초)까지 매달린 뒤 `TimeoutExpired` → `None`으로 실패 처리한다.
   → **배포본에서 웹뷰 로그인은 성공할 수 없었다.**
   실측: 로그인 창을 닫고 45초 뒤에도 `hasExited=False`, `console.log`에 `SystemExit: 0`.
2. **러너의 빈 창이 그대로 보인다.** 파이썬이 헬퍼로 갈라지기 전에 러너가 자기 창을 먼저
   띄우는데 아무것도 그려지지 않는다. 1번 때문에 로그인이 끝나도 닫히지 않는다.
3. **부모의 `FLET_*` 실행시 변수를 자식이 물려받는다.** `helper_env()`가 `os.environ`을
   통째로 복사해 `FLET_SERVER_PORT`·`FLET_PYTHON_CALLBACK_SOCKET_ADDR` 등이 넘어갔고, 자식
   러너가 그 값을 재사용해 **부모의 Flet 서버 소켓을 공유**했다. 그래서 1번을 고쳐 헬퍼가
   실제로 종료되자 **부모 앱까지 함께 종료**됐다(1번 수정 전에는 자식이 죽지 않아 이 결함이
   드러나지 않았다 — 다만 상한 도달 후 부모가 자식을 죽이는 시점에 같은 일이 벌어졌을 것이다).
   실측: 부모는 `login_and_capture()` 안에서 사라졌고(계측 표시자가 `1-enter`에서 멈춤),
   `FLET_*`를 빼자 `2-returned … 5-finally`까지 진행하며 30초 뒤에도 살아 있었다.

## 4. 테스트 케이스 리스트 (인수 기준)

- **Test-1**: `gui.main()`은 헬퍼 모드에서 `exit_process(run_helper())`로 **프로세스를**
  끝낸다. `SystemExit` 전파로는 통과하지 못한다.
- **Test-2**: `run_helper()`가 예외를 던져도 `gui.main()`은 0이 아닌 코드로 프로세스를
  끝낸다(부모가 상한까지 매달리지 않는다). **`BaseException`(`SystemExit`·
  `KeyboardInterrupt`)에도 마찬가지다** — `except Exception`만으로는 빠져나가므로 `finally`로
  잠근다.
- **Test-3**: `exit_process(code)`는 stdout·stderr를 flush한 뒤 `os._exit(code)`를 부른다.
  `sys.exit`을 쓰면 안 된다.
- **Test-4**: `hide_host_windows`는 **같은 pid + Flutter 러너 클래스** 창만 숨긴다. 다른
  프로세스의 같은 클래스 창(사용자가 따로 띄운 앱 본체)과 다른 클래스 창은 건드리지 않는다.
- **Test-5**: `run_helper()`는 `webview.start()` **전에** 창 숨김을 시도한다(뒤로 밀면
  `start()`가 블록하는 동안 빈 창이 계속 보인다).
- **Test-6**: 창 숨김이 실패해도 `run_helper()`는 로그인 창을 띄운다(표시상의 개선이 기능을
  막으면 안 된다).
- **Test-7**: 창 숨김은 **배포본 + win32**에서만 시도한다(개발 실행에는 러너 창이 없고,
  탐색 수단이 win32 API다).
- **Test-8**: `helper_env()`는 부모의 `FLET_*` 변수를 물려주지 않는다. 그 밖의 환경
  (`PATH`·프록시 등)은 그대로 상속한다.

적대적 리뷰(신선 컨텍스트)에서 나온 추가 케이스:

- **Test-9**: 자식의 배포본 판정은 부모가 넘긴 :data:`HELPER_BUNDLED_ENV`로 한다. Test-8이
  `FLET_*`를 지우므로 `_is_bundled()`가 보는 flet 변수는 자식에서 근거가 될 수 없다
  (자식 러너가 그 값을 파이썬 시작 전에 다시 세워 주는지는 flet 버전·플랫폼에 달렸다).
  `helper_env()`는 배포본일 때만 이 표시를 세우고, 개발 실행에서는 남기지 않는다.
- **Test-10**: `run_helper()`는 **수거가 끝난 뒤** 정리 단계에서 터진 예외는 삼키고 0을
  돌려준다(그러지 않으면 부모가 returncode만 보고 이미 기록된 쿠키를 버린다). 반대로 아직
  아무것도 수거하지 못한 채 터졌으면 그 예외를 그대로 올려 보낸다.
- **Test-11**: 쓸 만한 결과를 못 얻었을 때 부모는 자식의 **stderr**를 로그로 옮긴다.
  **stdout은 옮기지 않는다** — 번들 러너가 환경변수 전체를 stdout에 찍기 때문이다
  (`TODO.md`). 성공 경로에서는 아무것도 경고로 남기지 않는다.

E2E(실기)는 §5. 실제 계정 로그인 성공까지의 확인은 `TODO.md`에 남긴다.

## 5. 수정 후 실측 (같은 기기, 같은 스크립트)

```
helper-up  procs=[35504,46020]
           [46020|WindowsForms10...|네이버 로그인]
           [35504|FLUTTER_RUNNER_WIN32_WINDOW|네이버 블로그/카페 백업]   <- 빈 창 없음
(로그인 창을 닫음)
t=+3s ~ t=+30s  procs=[35504]
           [35504|FLUTTER_RUNNER_WIN32_WINDOW|네이버 블로그/카페 백업]   <- 부모는 그대로
```

헬퍼는 3초 안에 사라지고(수정 전: 330초 상한까지 안 끝남), 빈 창은 뜨지 않으며, 부모 앱은
살아남는다.

> 측정 방법: 설치된 배포본의 추출 소스
> (`%APPDATA%\Your Company\Naver Blog Backup\flet\app\`)를 이 저장소의 소스로 교체해 **실제
> 번들 런타임**에서 돌렸다. 변경이 순수 파이썬이라 `flet build` 산출물과 같은 코드가 돈다.
> 전체 재빌드로의 확인은 남아 있다(`TODO.md`).

## 6. 기각한 대안

- **부모가 결과 파일을 폴링하고 자식을 죽인다**: 증상(부모가 매달림)만 덮는다. 자식이 안
  죽는 것이 원인이므로 자식 쪽에서 끝낸다.
- **헬퍼를 별도 실행 파일로 분리**: 빈 창 문제의 진짜 근본 해결이지만 `flet build` 번들에
  `python.exe`가 없어(확인: `python312.dll`만 있다) 패키징 구조를 크게 바꿔야 한다. 이번
  회귀 수정의 범위를 넘는다.
- **`FLET_*` 중 포트 두 개만 제거**: 러너가 세우는 변수 목록은 flet 버전에 따라 늘어난다.
  접두사로 한 번에 거르고, 자식 러너가 스스로 세우게 두는 편이 버전 변화에 안전하다.

## 7. 코드 포인터

- `src/naver_post_crawler/cookie_login.py`: `exit_process`, `hide_host_windows`,
  `_hide_runner_windows`, `hide_helper_host_window`, `helper_env`, `run_helper`.
- `src/naver_post_crawler/gui.py`: `main()`의 헬퍼 분기.
- 테스트: `tests/test_cookie_login.py`(helper-exit 절), `tests/test_gui.py`(헬퍼 진입 판정).
