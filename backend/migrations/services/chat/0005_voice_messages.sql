ALTER TABLE media_assets ADD COLUMN waveform jsonb;

ALTER TABLE messages DROP CONSTRAINT ck_messages_text_content,
    ADD CONSTRAINT ck_messages_text_content CHECK (
        (deleted_at IS NULL AND position(chr(13) in text) = 0 AND (
            (kind = 'text' AND asset_id IS NULL AND sticker_id IS NULL AND char_length(text) BETWEEN 1 AND 4096 AND text ~ '\S') OR
            (kind IN ('photo','video','file') AND asset_id IS NOT NULL AND sticker_id IS NULL AND char_length(text) <= 1024) OR
            (kind = 'voice' AND asset_id IS NOT NULL AND sticker_id IS NULL AND text = '' AND mentions = '[]'::jsonb) OR
            (kind = 'sticker' AND asset_id IS NULL AND sticker_id IS NOT NULL AND text = '')
        )) OR
        (deleted_at IS NOT NULL AND text = '' AND asset_id IS NULL AND sticker_id IS NULL AND mentions = '[]'::jsonb)
    );
