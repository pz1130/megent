CREATE VIRTUAL TABLE history_fts USING fts5(body, content='', contentless_delete=1, detail=full,
                                            tokenize='porter unicode61');
INSERT INTO history_fts(history_fts, rank) VALUES ('secure-delete', 1);
