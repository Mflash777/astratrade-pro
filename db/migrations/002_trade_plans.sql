-- Bracket legs and the full trade plan (sizing, scenarios, data provenance) for each recommendation.
ALTER TABLE trade_recommendations ADD COLUMN IF NOT EXISTS take_profit_price DOUBLE PRECISION;
ALTER TABLE trade_recommendations ADD COLUMN IF NOT EXISTS stop_loss_price DOUBLE PRECISION;
ALTER TABLE trade_recommendations ADD COLUMN IF NOT EXISTS plan_json TEXT;
