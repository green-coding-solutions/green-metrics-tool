ALTER TABLE machines ADD COLUMN IF NOT EXISTS needs_reboot boolean NOT NULL DEFAULT false;
