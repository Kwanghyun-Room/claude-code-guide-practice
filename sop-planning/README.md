# S&OP What-if Planner (PoC)

현업이 확정한 DP·DS 생산계획을 **Base**로 받아 수불만 계산하고, 시나리오가 생기면 **영향받는 부분만** 다시 계산한다(계획 입력형, B안). 그래서 Base 대비 차이가 곧 시나리오 효과다.

| 시나리오 | 무엇을 바꾸나 | 엔진이 하는 일 |
|---|---|---|
| 판매계획 증가 (`DEMAND`) | 권역·제품·SKU 판매계획 ± % | 늘어난 SKU만 DP 추가 배정 (Lock 밖, 빈 슬롯, priority 순) → DS가 모자라면 DS 추가 착수 또는 추가분 취소 |
| DS 품질 미승인 (`DS_REJECT`) | 진행 중이거나 계획된 DS 배치 1개 | DS 재고에서 빼고 → DS 추가 착수 시도 → 그래도 모자라면 그 DS를 쓰는 DP 배치 취소 → RTF 미충족 |

외부 패키지 없이 Python 3.9 이상에서 돈다.

## 실행

`sop-planning` 폴더에서 실행한다.

```bash
python3 -m sop_planning check    --data data/sample                 # L1 입력·수불 검증
python3 -m sop_planning validate --data data/sample --expected data/sample/expected_base.csv   # L2
python3 -m sop_planning run      --data data/sample --out out       # KPI 비교표 + 이벤트 + 결과 CSV
python3 -m sop_planning report   --data data/sample --out out/report.html   # HTML 비교 보고서
python3 -m sop_planning assumptions --data data/sample          # 가정 목록과 현업 확인 상태 (--init: 기본 파일 만들기)
python3 -m sop_planning serve    --data data/sample                 # 로컬 웹 화면 (기준정보·제약, 시나리오)
python3 -m unittest discover -s tests                                # 테스트
```

`run`과 `report`는 `--scenario S2 S3`처럼 시나리오를 골라 돌릴 수 있다. 생략하면 `scenarios.csv`의 시나리오를 전부 돌린다.

## 웹 화면 (`serve`)

`serve`는 이 PC에서만 열리는 웹 화면을 띄운다(`http://127.0.0.1:8765/`, `--port`로 변경, `--no-browser`면 브라우저를 열지 않음). 외부 라이브러리와 인터넷 연결 없이 동작하고, 계산은 CLI와 같은 엔진을 쓴다.

화면은 **기준정보·제약**, **시나리오**, **비교**, **가정 관리** 네 탭이다. CSV를 고친 뒤 **다시 읽기**를 누르면 반영된다.

**기준정보·제약** (읽기 전용)

- DP 생산능력: Site × 월의 Base 계획 배치 / 월 슬롯. Lock 구간, 공급이 기간 밖인 달, 판매계획이 늘 때 추가로 쓸 수 있는 빈 슬롯을 표시한다
- 허가: Site × UDP SKU 허가와 Base 배치 수, SKU별 추가 가능 슬롯(허가 Site의 빈 슬롯 합계). 허가 없는 Site에 Base 배치가 있으면 빨갛게 표시한다
- DS 라인 능력, 제품·Site 기준값, L1 검증 결과
- 허가 표의 `–` 칸이나 DP 생산능력의 추가 가능 숫자를 누르면, 그 조건(허가 취득, 슬롯 증설)을 넣은 채로 시나리오 탭이 열린다

**시나리오**

- 왼쪽에서 조건을 고른다: 판매계획 증감, DS 품질 미승인, 슬롯 증설, 허가 취득. `levers.csv`의 시나리오를 불러와 고쳐 써도 된다
- 오른쪽에 Base 대비 결과가 나온다: KPI, SKU×월 미충족, DS 재고 추이, 바뀐 배치, 이벤트 로그, 이 조건에 걸리는 현업 미확인 가정
- 주소 끝에 `#scenario=S4`처럼 붙이면 그 시나리오를 바로 연다
- **저장:** ID·이름·설명을 적고 저장하면 입력 폴더의 `scenarios.csv`와 `levers.csv`에 쓴다. 그래서 CLI의 `run`·`report`도 저장된 시나리오를 그대로 쓴다
  - 이미 있는 ID면 덮어쓸지 묻는다. 불러온 시나리오는 같은 자리에서 바뀐다
  - 저장 전에 계산을 한 번 돌려서, 없는 배치·Site 같은 잘못된 조건은 파일에 쓰지 않는다
  - 다른 시나리오의 행, 열 순서, 인코딩(Excel용 BOM)은 그대로 둔다. 쓰기 직전 원래 파일을 `.bak`으로 남긴다
  - Excel에서 파일을 열어 둔 채 저장하면 실패할 수 있다(특히 Windows). 그때는 파일을 닫고 다시 저장한다
  - 불러온 시나리오는 삭제할 수도 있다

**비교**

- 저장된 시나리오를 최대 8개 골라 Base와 나란히 본다. 시나리오 탭에서 만든 저장 전 조합도 한 열로 넣을 수 있다
- 열 머리에 각 시나리오의 조건이 적혀 있다(예: "US 판매계획 +20% (2027-04~12)")
- 표: 핵심 지표(Base보다 나쁘면 빨강, 좋으면 초록, 시나리오 중 가장 좋은 값에 ★), SKU별 미충족과 처음 모자라는 달, Site별 추가·취소 배치(Lock 구간 취소 따로), DS 제품별 최저 재고
- 시나리오 이름을 누르면 시나리오 탭에서 자세히 본다. 주소 끝에 `#compare=S1,S4`처럼 붙이면 바로 비교한다
- **HTML 보고서 내려받기:** 고른 저장 시나리오로 CLI `report`와 같은 파일을 받는다(저장 전 조합은 들어가지 않는다)

**가정 관리**

- A01~A16의 상태(제안 → 현업 확인 → 확정)와 비고를 바꾸고, 옵션 가정은 값도 바꾼다. 저장하면 입력 폴더의 `assumptions.csv`에 쓴다(없으면 만든다). 시나리오 저장과 같이 `.bak`을 남기고, 다른 행·열 순서·BOM은 그대로 둔다
- **영향 칸:** 옵션 가정마다 현업이 고를 법한 다른 값으로 Base와 저장된 시나리오를 다시 계산해, 결과가 얼마나 바뀌는지 보여 준다(충족률 0.5%p 이상이면 "큼")
- **현업에 먼저 물어볼 가정:** 확정 안 된 가정 중 영향이 큰 순서. 샘플에서는 A13(못 맞춘 판매계획), A09(등급 순서)가 먼저다
- 값을 바꾸면 저장 전에 미리 보기가 나온다: Base·시나리오별 지금 → 바꾼 값, `expected_base.csv`가 있으면 L2 차이 건수. 옵션은 Base 계산도 바꾸므로, L2 차이가 늘면 현업 계획과 계산 방식이 어긋난다는 신호다
- 기록 가정(값이 입력 파일이나 모델 구조에서 정해지는 것)은 상태와 비고만 바꿀 수 있다. 주소 끝 `#assumptions`로 바로 연다

기준정보를 화면에서 고치지 않는 이유: 원본은 현업 파일이고, 여기서 고치면 Base가 현업 계획과 달라져 L2 검증이 깨진다. 슬롯 증설이나 허가 취득처럼 바꿔 보고 싶은 기준정보는 시나리오 조건으로 다룬다.

서버는 127.0.0.1에만 열리고, Host 헤더가 127.0.0.1·localhost가 아닌 요청과 JSON이 아닌 POST는 거절한다. 다른 웹사이트가 사용자 브라우저를 통해 이 서버를 부르지 못하게 하려는 것이다.

## 입력 (CSV 폴더 하나)

월은 모두 `YYYY-MM` 형식으로 쓴다. 계획 기간은 `demand.csv`에 나온 첫 달부터 마지막 달까지다. 계획 시작 전에 착수한 배치(진행 중인 배치)는 시작월보다 이른 달로 적는다.

| 파일 | 열 | 비고 |
|---|---|---|
| `products.csv` | product_id, dp_batch_units, ds_kg_per_dp_batch, ds_batch_kg, ds_ss_months, dp_ss_months | DS 환산량은 함량·Overfill·수율을 미리 곱한 값 |
| `skus.csv` | sku_id, product_id, region, grade | UDP SKU = 제품 × 허가 권역. 공급이 부족하면 등급 B부터 줄인다 |
| `dp_sites.csv` | site_id, type, slots, priority, dp_lt, ds_transfer_lt, lock_months | priority는 **추가 배정할 때만** 쓴다 |
| `ds_lines.csv` | line_id, slots, prod_lt, qa_lt | 승인월 = 착수월 + prod_lt + qa_lt |
| `demand.csv` | sku_id, month, qty | 월별 판매계획 |
| `initial_stock.csv` | item_type(SKU/DS), item_id, qty | SKU는 unit, DS는 kg (승인 재고) |
| `planned_dp_batches.csv` | batch_id, sku_id, site_id, prod_month, supply_month, units, ds_kg | **현업 확정 DP 계획.** supply_month, units, ds_kg는 비워 두면 기준정보로 채운다 |
| `planned_ds_batches.csv` | batch_id, product_id, line_id, start_month, approve_month, kg | **현업 확정 DS 계획.** approve_month와 kg는 비워 둘 수 있다 |
| `site_licenses.csv` | site_id, product_id, region | 선택. Site가 생산 허가를 가진 제품 × 권역. `*`는 전체. 파일이 없으면 모든 Site가 모든 권역 허가를 가진 것으로 본다(A12) |
| `scenarios.csv` | scenario_id, name, description, ds_replan(Y/N) | 선택 |
| `levers.csv` | scenario_id, lever_type, target, from_month, to_month, value | DEMAND의 target은 `*`, 권역, 제품, SKU 중 하나. DS_REJECT의 target은 DS batch_id. CAPACITY(슬롯 증설)의 target은 site_id, value는 늘릴 월 슬롯 수. LICENSE(허가 취득)의 target은 `Site:SKU`, from_month는 허가가 적용되는 생산월 |
| `assumptions.csv` | id, name, value, status, key, applies, note | 선택. 가정 목록과 계산 옵션(아래). 없으면 내부 기본값을 쓰고 모두 '제안' 상태로 본다 |

L2 검증용 `expected_base.csv`의 열은 item_type, item_id, month, end이고, 선택으로 cover_months를 더 넣을 수 있다. 현업 Excel의 월말 재고를 이 형식으로 옮긴다.

## 가정과 옵션 (`assumptions.csv`)

PoC팀이 기본값을 정해 계산을 진행하고, 현업은 확인만 한다. 가정마다 `status`를 `제안` → `현업 확인` → `확정`으로 바꿔 관리한다(웹 화면의 가정 관리 탭이나 Excel에서). `확정`이 아닌 가정은 보고서 맨 위의 경고 띠, 시나리오별 목록, 가정 표에 **현업 미확인**으로 표시되고, `run` 출력 끝에도 나온다. `applies`(ALL / DEMAND / DS_REJECT / L2)는 그 가정이 어느 시나리오에 걸리는지를 정한다.

`key`가 있는 가정은 엔진 옵션이라서, `value`를 바꾸면 계산이 바뀐다.

| ID | key | 기본값 | 바꾸면 |
|---|---|---|---|
| A07 | `ss_lookahead_months` | 3 | 안전재고 = 다음 N개월 평균 × 안전재고 개월 |
| A09 | `grade_order` | `A>B` | 앞 등급을 끝까지 지키고 뒤 등급부터 줄인다. 추가 배정도 이 순서 |
| A10 | `qa_known_months_before` | 0 | QA 미승인을 승인 예정월보다 N개월 먼저 안다 → 회복 착수와 취소 가능 시점이 당겨짐 |
| A13 | `unmet_policy` | `backlog` | `lost`면 못 맞춘 판매계획을 이월하지 않고 그 달 손실로 본다. 기말 미충족 = 손실 합계 |
| A14 | `l2_tol_end` | 0.5 | L2 기말 재고 허용 오차 (`validate --tol`이 있으면 그 값 우선) |
| A15 | `l2_tol_cover` | 0.05 | L2 재고 개월 허용 오차 |
| A16 | `cancel_outside_lock_first` | `Y` | `N`이면 DP 취소 시 Lock 여부를 보지 않는다 |

`key`가 없는 가정(A01~A06, A08, A11, A12)은 입력 데이터(products.csv, dp_sites.csv 등)에서 오거나 모델 구조라서, 값을 바꾸려면 해당 입력 파일을 고친다. 파일에 없는 ID는 기본값이 '제안' 상태로 채워진다.

## 계산 규칙

- **SKU 수불:** 기초 + 입고 − RTF = 기말. 못 맞춘 판매계획은 다음 달로 이월한다(A13).
- **DS 수불:** 기초 + QA 승인 − DP 투입 = 기말. DP 투입월 = 생산월 − ds_transfer_lt.
- **안전재고:** 기준월 다음 3개월(A07) 평균 판매계획(DS는 평균 투입량) × 안전재고 개월.
- **DP 추가 배정 목표:** 늘어난 판매계획 기준의 안전재고. Base가 이미 그 달에 안전재고 아래였다면 Base 수준까지만 채운다. 그래서 Base의 문제가 시나리오 효과에 섞이지 않는다.
- **허가:** 판매계획이 늘어 DP를 추가할 때 `site_licenses.csv`에 허가가 있는 Site에만 넣는다(A12). 허가 Site에 빈 슬롯이 없으면 그 SKU는 미충족으로 남고, 이벤트에 허가 Site 목록이 나온다. Base 계획에 허가 없는 Site 배치가 있거나 허가 Site가 하나도 없는 SKU가 있으면 L1이 경고한다.
- **기준정보 변경 조건:** CAPACITY와 LICENSE는 판매계획이 늘어 DP를 추가 배정할 때만 쓰인다. 그래서 판매계획 증가 조건과 함께 써야 효과가 있다. 슬롯 감소나 허가 취소는 이미 잡힌 Base 배치를 옮겨야 해서 아직 지원하지 않는다.
- **Lock:** 계획 시작부터 `lock_months` 개월 동안은 DP를 추가 배정하지 않는다. DS 부족 때문에 어쩔 수 없이 Lock 구간 배치를 취소하면 "Lock 구간"으로 표시한다(용역비 확인용).
- **알게 되는 시점:** QA 미승인은 기본으로 승인 예정월에 알게 된다고 가정한다(A10). 그보다 앞선 DS 추가 착수나, 그 전에 이미 DS를 투입한 DP 배치의 취소는 하지 않는다. 시나리오가 추가한 배치도 같다.
- **DP 취소 순서:** 시나리오 추가분 → Lock 밖(A16) → 뒤 등급(A09) → 부족한 달에 가까운 배치.
- 시나리오는 Base보다 **더** 나빠진 DS 부족만 해결한다. Base 자체의 DS 음수는 L1 오류로 먼저 고쳐야 한다.

## 샘플 데이터

`data/sample`은 `tools/make_sample.py`로 만든 가상 데이터다. 이전 What-if 미니 데모와 같은 구성(제품 PA·PB, 권역 US·EU·ROW, Site CMO-A·CMO-B·INH, DS 라인 1개, 2027년 12개월)이다. `expected_base.csv`는 엔진의 Base 결과를 현업 값인 것처럼 저장한 연습용 파일이다.

| | Base | S1 판매계획 증가 | S2 DS 품질 미승인 | S3 동시 | S4 증가 + INH 허가 취득 |
|---|---|---|---|---|---|
| 충족률 | 100% | 98.2% | 95.5% | 91.7% | 100% |
| DP 추가 / 취소 | 0 / 0 | 4 / 0 | 0 / 6 | 3 / 8 | 8 / 0 |
| DS 추가 착수 | 0 | 0 | 0 | 1 | 1 |

샘플의 `site_licenses.csv`에서 INH는 PB의 US·ROW 허가가 없다. 그래서 S1에서 PA-US 증가분은 INH에 추가해 흡수하지만, PB-US는 허가 Site(CMO-A, CMO-B) 슬롯이 이미 차 있어 13,000 unit이 미충족으로 남는다. 허가 파일을 빼거나, S4처럼 INH가 2027-04부터 PB-US 허가를 받는다고 하면 8배치를 추가해 전량 충족한다.

S2에서는 4월에 미승인을 알아도, DS 리드타임이 3개월이라 5~6월 부족을 DS 추가 착수로 막지 못한다.

## 실데이터로 바꿀 때

1. `data/<이름>/` 폴더를 만들고 위 표의 CSV를 넣는다. 계획 파일 두 개는 현업 확정본을 쓴다. 실데이터는 저장소에 커밋하지 않는다. `.gitignore`가 `data/sample` 밖의 `data/` 폴더와 엑셀 파일을 막아 둔다.
2. `check`로 L1 검증을 하고, 오류(Base DS 음수, 배치 ID 중복)를 먼저 해결한다.
3. 현업 Excel의 월말 재고를 `expected_base.csv`로 옮겨 `validate`를 돌린다. 차이가 0이 되거나 원인을 설명할 수 있어야 시나리오 결과를 믿을 수 있다.
4. `levers.csv`에 시나리오를 적고 `report`를 돌린다.

## 아직 없는 것

- 가정을 누가 언제 확정했는지 기록(지금은 비고 칸에 적는다)
- 슬롯 감소, 허가 취소·지연처럼 Base 배치를 옮겨야 하는 기준정보 변경
- 계획 생성형(A안, L3 검증). Base DP·DS 계획을 엔진이 직접 짜는 기능
- 취소된 DP 배치를 다른 달이나 다른 Site로 다시 배정하는 기능
- CMO별 Binding·Semi-binding 구분, 약정 물량, 용역비 손익
- 월 안의 투입 순서(월 단위 계산의 한계)
