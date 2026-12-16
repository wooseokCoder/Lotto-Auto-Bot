import csv
import json
import random
import os
import argparse
import sys
from datetime import datetime

# 당첨 데이터 수집 모듈 연동
from file1_history_manager import update_history

# 구글 시트 라이브러리
import gspread
from oauth2client.service_account import ServiceAccountCredentials

# --- 경로 설정 ---
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(SCRIPT_DIR, 'lotto_history.csv')
MY_PICKS_FILE = os.path.join(SCRIPT_DIR, 'my_picks.json')
JSON_KEY_FILE = os.path.join(SCRIPT_DIR, 'lotto_key.json')

# 구글 시트 설정
GOOGLE_SHEET_NAME = '로또기록표'
SHEET1_NAME = '결과기록'   # 결과 누적용
SHEET2_NAME = '이번주번호' # 이번주 번호 10개용

# my_picks.json 에 보관할 "최근 회차" 수 (롤링 보관).
# 2 로 두면 "직전 회차 + 이번 회차" 두 개를 유지한다.
# 일요일 당첨확인이 누락/지연돼도 직전 회차 번호가 살아있어 다음 실행 때 채점(복구)할 수 있다.
# 2주 연속으로 실행이 펑크나는 상황까지 버티고 싶으면 이 값을 3 이상으로 올리면 된다.
MAX_KEEP_ROUNDS = 2


class LottoEngine:
    def __init__(self):
        self.history_set = set()
        self.latest_draw = None
        self.load_history()

    def load_history(self):
        """lotto_history.csv(역대 당첨번호)를 읽어 메모리에 올린다. 마지막 행이 최신 추첨 회차."""
        self.history_set.clear()
        self.latest_draw = None
        if not os.path.exists(HISTORY_FILE):
            return
        try:
            with open(HISTORY_FILE, 'r', encoding='utf-8') as f:
                reader = csv.reader(f)
                next(reader, None)
                for row in reader:
                    if not row: continue
                    nums = tuple(sorted([int(x) for x in row[1:7]]))
                    self.history_set.add(nums)
                    self.latest_draw = {
                        "drwNo": int(row[0]),
                        "winning_nums": set([int(x) for x in row[1:7]]),
                        "bonus": int(row[7])
                    }
        except: pass

    # --- 번호 추천 조건 필터링 검증 함수 ---
    def check_filters(self, numbers):
        # [체크 1] 연속된 숫자 제한 검증
        # 3개 이상 연속으로 붙어 있는 숫자가 있으면 제외 (예: 1, 2, 3 또는 14, 15, 16)
        consecutive_cnt = 0
        for i in range(len(numbers) - 1):
            if numbers[i+1] - numbers[i] == 1:
                consecutive_cnt += 1
                if consecutive_cnt >= 2: # 연속차가 2번 = 3개 숫자 연속
                    return False
            else:
                consecutive_cnt = 0

        # [체크 2] 6개 번호의 총합 범위 검증
        # 번호 6개의 합계가 100 이상 ~ 180 이하인 조합만 합격
        if not (100 <= sum(numbers) <= 180):
            return False

        # [체크 3] 번호 간 차이값(Diff) 다양성 검증
        # 번호 쌍 간의 모든 차이값 집합의 수가 일정 기준 이상이어야 균형 잡힌 조합으로 인정
        diffs = set()
        for i in range(6):
            for j in range(i + 1, 6):
                diffs.add(numbers[j] - numbers[i])
        if (len(diffs) - 5) < 7:
            return False

        return True

    # =====================================================================
    # 내 번호 저장소(my_picks.json) 관리
    #  - 구조: { "rounds": [ {"drw_no":회차, "picks":[[..6개..], ...], "scored":채점여부}, ... ] }
    #  - 최근 MAX_KEEP_ROUNDS 개 회차만 롤링 보관한다.
    # =====================================================================
    def load_picks_store(self):
        """내 번호 저장소를 읽어 항상 신형식({"rounds":[...]})으로 돌려준다.
        예전 1회분 형식({"target_drw_no":.., "picks":..})이면 자동으로 신형식 1건으로 변환한다."""
        if not os.path.exists(MY_PICKS_FILE):
            return {"rounds": []}
        try:
            with open(MY_PICKS_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            return {"rounds": []}

        # 신형식
        if isinstance(data, dict) and "rounds" in data:
            return data
        # 구형식 → 신형식 마이그레이션 (아직 채점 안 된 것으로 간주)
        if isinstance(data, dict) and "target_drw_no" in data:
            return {"rounds": [{
                "drw_no": data["target_drw_no"],
                "picks": data.get("picks", []),
                "scored": False
            }]}
        return {"rounds": []}

    def save_picks_store(self, store):
        """내 번호 저장소를 파일에 저장한다."""
        with open(MY_PICKS_FILE, 'w', encoding='utf-8') as f:
            json.dump(store, f, indent=4, ensure_ascii=False)

    def get_winning_info(self, drw_no):
        """lotto_history.csv 에서 특정 회차의 당첨번호를 찾는다. 없으면(아직 추첨 전) None."""
        if not os.path.exists(HISTORY_FILE):
            return None
        with open(HISTORY_FILE, 'r', encoding='utf-8') as f:
            reader = csv.reader(f)
            next(reader, None)  # 헤더 건너뜀
            for row in reader:
                if not row: continue
                if row[0] == str(drw_no):
                    return {"nums": set(int(x) for x in row[1:7]), "bonus": int(row[7])}
        return None

    def score_round(self, picks, winning_info):
        """내가 산 여러 게임(picks)을 당첨번호와 대조해 가장 높은 등수 결과를 돌려준다."""
        best = {"rank_val": 7, "rank_str": "낙첨", "matched": 0, "nums": []}
        for nums in picks:
            # [당첨 대조 1] 내 번호 6개와 당첨 번호 6개의 일치 개수
            matched = len(winning_info['nums'].intersection(set(nums)))
            # [당첨 대조 2] 보너스 번호 일치 여부
            is_bonus = winning_info['bonus'] in nums
            # [당첨 대조 3] 등수 판정
            rank_val, rank_str = 7, "낙첨"
            if matched == 6:
                rank_val, rank_str = 1, "1등"
            elif matched == 5 and is_bonus:
                rank_val, rank_str = 2, "2등"
            elif matched == 5:
                rank_val, rank_str = 3, "3등"
            elif matched == 4:
                rank_val, rank_str = 4, "4등"
            elif matched == 3:
                rank_val, rank_str = 5, "5등"
            # 가장 높은 등수(숫자가 작을수록 상위) 유지
            if rank_val < best["rank_val"] or (rank_val == best["rank_val"] and matched > best["matched"]):
                best = {"rank_val": rank_val, "rank_str": rank_str, "matched": matched, "nums": nums}
        return best

    def settle_pending(self, store):
        """저장소 안에서 '아직 채점 안 됐는데 추첨 결과는 나온' 회차를 전부 채점한다.
        - check(일요일) 와 gen(월요일) 양쪽에서 호출한다. 그래서 일요일 실행이 누락/지연돼도
          다음 실행 때 밀린 회차를 자동으로 메운다(self-heal).
        - scored=True 플래그로 중복 기록을 막는다(이미 채점한 회차는 다시 올리지 않음).
        반환값: 이번에 새로 채점한 회차 수."""
        scored_count = 0
        for r in sorted(store["rounds"], key=lambda x: x["drw_no"]):
            if r.get("scored"):
                continue
            win = self.get_winning_info(r["drw_no"])
            if not win:
                print(f"  - {r['drw_no']}회차: 아직 추첨 결과 없음 → 채점 보류")
                continue
            best = self.score_round(r["picks"], win)
            print(f"  - {r['drw_no']}회차 채점 결과: {best['rank_str']} (일치 {best['matched']}개)")
            # 결과기록 시트에 한 줄 추가
            self.upload_result_to_sheet(r["drw_no"], best)
            r["scored"] = True
            scored_count += 1
        return scored_count

    # =====================================================================
    # gen : 번호 생성 (할 일이 많으므로 아래 단계를 '하나씩 순서대로' 처리)
    # =====================================================================
    def generate_numbers(self, count=15):
        # [1/5] 당첨 이력 CSV 최신화
        print(">>> [1/5] 로또 당첨 이력 데이터 최신화 확인...")
        update_history()
        self.load_history()

        # [2/5] 밀린(미채점) 회차 먼저 채점 (일요일 당첨확인이 누락/지연됐어도 여기서 보충)
        print(">>> [2/5] 미채점 회차 확인 및 보충 채점...")
        store = self.load_picks_store()
        settled = self.settle_pending(store)
        if settled == 0:
            print("  (보충 채점할 회차 없음)")

        # [3/5] 이번(다가올) 회차 번호 생성
        target_drw_no = (self.latest_draw['drwNo'] + 1) if self.latest_draw else 1
        exists = next((r for r in store["rounds"] if r["drw_no"] == target_drw_no), None)
        if exists:
            # 이미 이번 회차 번호가 있으면 덮어쓰지 않는다 (중복 gen 방지 = 멱등).
            # 이게 없으면, 지연 등으로 gen 이 두 번 돌 때 미채점 회차가 밀려 사라질 수 있다.
            print(f">>> [3/5] {target_drw_no}회차 번호가 이미 존재 → 생성 생략")
            self.save_picks_store(store)
            return

        print(f">>> [3/5] [{target_drw_no}회차] 번호 생성 중...")
        results = []
        attempts = 0
        while len(results) < count:
            attempts += 1
            # 1~45 중 무작위 6개 난수 추출 후 오름차순 정렬
            candidate = sorted(random.sample(range(1, 46), 6))
            # [체크 A] 역대 1등 당첨 이력과 완전히 동일한 조합은 제외
            if tuple(candidate) in self.history_set:
                continue
            # [체크 B] 필터 조건 통과 여부 검증
            if not self.check_filters(candidate):
                continue
            results.append(candidate)
            if attempts % 10000 == 0:
                print(f"{attempts}...", end='\r')
        store["rounds"].append({"drw_no": target_drw_no, "picks": results, "scored": False})
        print(f"\n-> {count}게임 생성 완료.")

        # [4/5] 롤링 정리 : 최근 MAX_KEEP_ROUNDS 회차만 남기고, '채점완료된 오래된 것부터' 삭제
        print(f">>> [4/5] 보관 회차 정리 (최근 {MAX_KEEP_ROUNDS}회 유지)...")
        store["rounds"].sort(key=lambda r: r["drw_no"])
        while len(store["rounds"]) > MAX_KEEP_ROUNDS:
            # 채점이 끝난 가장 오래된 회차를 우선 삭제한다. (미채점 회차는 최대한 보호)
            idx = next((i for i, r in enumerate(store["rounds"]) if r.get("scored")), None)
            if idx is None:
                idx = 0  # 전부 미채점이면 상한 유지를 위해 가장 오래된 것 삭제
            removed = store["rounds"].pop(idx)
            print(f"  - {removed['drw_no']}회차 보관 해제(삭제)")
        self.save_picks_store(store)

        # [5/5] 구글 시트(이번주번호) 업로드
        print(">>> [5/5] 구글 시트(이번주번호) 업로드...")
        self.upload_picks_to_sheet(target_drw_no, results)

    # =====================================================================
    # check : 당첨 확인 (미채점 회차를 전부 채점 = self-heal)
    # =====================================================================
    def check_my_rank(self):
        # 1. 당첨 확인 전 먼저 당첨 이력 CSV 데이터를 최신화
        print(">>> [1/2] 로또 당첨 이력 데이터 최신화 확인...")
        update_history()
        self.load_history()

        print("\n>>> [2/2] 내 번호 당첨 결과 확인 중...")
        store = self.load_picks_store()
        if not store["rounds"]:
            print("구매/생성된 번호 파일(my_picks.json)이 없습니다.")
            return

        settled = self.settle_pending(store)
        self.save_picks_store(store)
        if settled == 0:
            print("채점할 회차가 없습니다 (아직 추첨 전이거나 모두 채점 완료).")

    # --- 구글 시트 연동 함수들 ---
    def get_gspread_client(self):
        if not os.path.exists(JSON_KEY_FILE):
            print("[패스] lotto_key.json 인증 키 파일이 없습니다.")
            return None
        try:
            scope = ['https://spreadsheets.google.com/feeds', 'https://www.googleapis.com/auth/drive']
            creds = ServiceAccountCredentials.from_json_keyfile_name(JSON_KEY_FILE, scope)
            return gspread.authorize(creds)
        except Exception as e:
            print(f"[에러] 구글 시트 API 인증 실패: {e}")
            return None

    def upload_picks_to_sheet(self, round_no, picks):
        """[시트2] 이번주 번호 업데이트 (기존 내용 지움)"""
        client = self.get_gspread_client()
        if not client: return

        try:
            try:
                sheet = client.open(GOOGLE_SHEET_NAME).worksheet(SHEET2_NAME)
            except Exception:
                print(f"[경고] 구글 시트 문서('{GOOGLE_SHEET_NAME}') 또는 탭('{SHEET2_NAME}')을 찾을 수 없습니다.")
                return

            print("구글 시트(이번주번호) 업데이트 중...", end='')
            sheet.clear()
            header = ["생성일시", "회차", "번호1", "번호2", "번호3", "번호4", "번호5", "번호6"]
            sheet.append_row(header)

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            rows = []
            for nums in picks:
                row = [now_str, f"{round_no}회"] + nums
                rows.append(row)

            sheet.append_rows(rows)
            print(" -> 성공!")

        except Exception as e:
            print(f"\n[업로드 실패] {e}")

    def upload_result_to_sheet(self, round_no, result):
        """[시트1] 결과 누적 기록 (행 추가)"""
        client = self.get_gspread_client()
        if not client: return

        try:
            try:
                sheet = client.open(GOOGLE_SHEET_NAME).worksheet(SHEET1_NAME)
            except Exception:
                print(f"[경고] 구글 시트 문서('{GOOGLE_SHEET_NAME}') 또는 탭('{SHEET1_NAME}')을 찾을 수 없습니다.")
                return

            print("구글 시트(결과기록) 저장 중...", end='')

            if not sheet.row_values(1):
                sheet.append_row(["날짜", "회차", "결과", "일치수", "내번호"])

            row_data = [
                datetime.now().strftime("%Y-%m-%d"),
                f"{round_no}회",
                result['rank_str'],
                f"{result['matched']}개",
                str(result['nums'])
            ]
            sheet.append_row(row_data)
            print(" -> 성공!")

        except Exception as e:
            print(f"\n[업로드 실패] {e}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument('--mode', choices=['gen', 'check'], required=False)
    args = parser.parse_args()

    engine = LottoEngine()

    mode = args.mode
    if not mode:
        print("1. 번호 생성 (gen)\n2. 결과 확인 (check)")
        sel = input("선택: ").strip()
        mode = 'gen' if sel in ['1', 'gen'] else 'check'

    if mode == 'gen':
        engine.generate_numbers(15)
    elif mode == 'check':
        engine.check_my_rank()
