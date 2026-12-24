DROP INDEX IF EXISTS idx_inst_code;
DROP INDEX IF EXISTS idx_offerings_course;
DROP INDEX IF EXISTS idx_reverse_sending;

CREATE INDEX IF NOT EXISTS idx_offerings_term_lookup
  ON class_offerings(term_id, institution_id, prefix, number);
