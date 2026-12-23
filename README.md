# 승도리 데이터 대시보드

원자재·음식료·반도체 가격과 한국·미국 내부자매매를 한 화면에서 보는, 비밀번호로 잠긴 웹앱입니다.

- **업데이트**: 매일 한국시간 07:10 / 12:40 / 16:10 / 20:10 (GitHub 사정으로 조금 늦을 수 있음)
- **잠금**: 가격 데이터를 비밀번호로 암호화(AES-256-GCM)해 올립니다. 비밀번호는 GitHub Secret `DASH_PASSWOR`에만 있습니다.
  암호화된 파일은 누구나 받을 수 있으니 추측하기 어려운 **10자 이상**을 쓰세요.

| 출처 | 품목 | 주기 |
|---|---|---|
| Yahoo Finance | 선물, 지수, 주가 | 지연 시세 |
| FRED (IMF) | 니켈·아연·철광석·팜유·연어 등 | 월평균 |
| TrendForce | D램·낸드 현물가/고정거래가 | 발표 시 |
| OpenDART | 한국 임원·주요주주 매수/매도 | 실행할 때마다 |
| SEC EDGAR (Form 4) | 미국 내부자 매수/매도 | 하루 한 번 (한국시간 낮 12시 이후) |

내부자매매에는 Secret 두 개가 필요합니다: `DART_API`(OpenDART 인증키), `SEC_CONTACT`(SEC가 요구하는 연락처 이메일).
최근 90일을 보관하며, 처음에는 최근 날짜부터 며칠에 걸쳐 채워집니다. 매수·매도만 담고 증여·스톡옵션 등은 제외합니다.

TrendForce는 과거 값을 제공하지 않아 첫 실행일부터 이력이 쌓입니다.
TrendForce와 Yahoo의 데이터에는 재배포 제한이 있으니 사이트 주소와 비밀번호를 널리 공개하지 마세요.

## 바꾸기

| 하고 싶은 것 | 방법 |
|---|---|
| 품목 추가·삭제 | `config.json` 수정 (`yahoo`: Yahoo 심볼, `fred`: FRED 시리즈 ID) |
| 비밀번호 변경 | Secret `DASH_PASSWOR` 수정 → Actions에서 Run workflow (메모리 가격 이력은 새로 시작) |
| 업데이트 시각 | `.github/workflows/update.yml`의 `cron` (UTC = 한국시간 − 9시간) |

저장소에 60일간 변경이 없으면 GitHub가 예약 실행을 멈춥니다. Actions 탭에서 다시 켜면 됩니다.

## 내 PC에서 테스트

```powershell
pip install cryptography
$env:DASH_PASSWORD = "테스트비번"; python scripts/fetch_prices.py
python -m http.server 8000 --directory site
```
