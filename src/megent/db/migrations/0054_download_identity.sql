ALTER TABLE computer_downloads ADD COLUMN device INTEGER;
ALTER TABLE computer_downloads ADD COLUMN creation TEXT;
UPDATE computer_downloads SET task_id=NULL WHERE device IS NULL OR creation IS NULL;
