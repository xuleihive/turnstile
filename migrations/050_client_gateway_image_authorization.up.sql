ALTER TABLE client_user_grant
ADD COLUMN image_revision BIGINT NOT NULL DEFAULT 1 CHECK (image_revision > 0);

CREATE FUNCTION advance_client_image_authorization_revision() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF ROW(NEW.image_digest, NEW.image_expires_at)
       IS DISTINCT FROM ROW(OLD.image_digest, OLD.image_expires_at) THEN
        NEW.image_revision := OLD.image_revision + 1;
    ELSE
        NEW.image_revision := OLD.image_revision;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER client_image_authorization_revision
BEFORE UPDATE ON client_user_grant
FOR EACH ROW EXECUTE FUNCTION advance_client_image_authorization_revision();