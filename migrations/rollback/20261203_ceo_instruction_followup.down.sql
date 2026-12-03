-- 데이터 보존형 롤백: 기존 CHECK·컬럼·이어가기 JSON 을 삭제하지 않고 자동 예약만 끈다.
UPDATE feature_flags SET enabled = FALSE WHERE flag_key = 'ceo_instruction_followup';
