-- Session display names (LEX-3096). An optional readable name the apps show for a
-- session ("Trainer", "Health"), separate from the RFC 1123 `name` handle, which is
-- unchanged. NULL means none: clients fall back to `name`. Written only by the targeted
-- description update (never the generic session update), like the descriptions.
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS display_name TEXT NULL;
