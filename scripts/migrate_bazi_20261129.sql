-- 上市日八字：农历日期 + 四柱（上市日 09:00 巳时）
ALTER TABLE stock ADD COLUMN IF NOT EXISTS list_lunar text;
ALTER TABLE stock ADD COLUMN IF NOT EXISTS bazi jsonb;
COMMENT ON COLUMN stock.list_lunar IS '上市日期对应农历（如 一九九一年四月初七）';
COMMENT ON COLUMN stock.bazi IS '上市日 09:00 四柱：{lunar_*, year, month, day, hour, text}';
