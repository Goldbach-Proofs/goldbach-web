-- Only the control-plane connection uses these transitions. Lifecycle owns a separate outbox protocol.
CREATE FUNCTION release_platform_claims(slug text, gap_id text, rev bigint, sha text)
RETURNS void LANGUAGE sql SET search_path FROM CURRENT AS $$
    UPDATE goldbach_leases SET released_at=unixepoch(),release_reason='superseded'
    WHERE desk=slug AND gap=gap_id AND task_rev=rev AND statement_sha256=sha
        AND verdict IS NULL AND released_at IS NULL AND finished_at IS NULL
        AND submitted_at IS NULL AND run_id IS NULL AND pr IS NULL AND head IS NULL
        AND receipt_id IS NULL AND received_at IS NULL AND checking_at IS NULL
        AND kernel_verified_at IS NULL AND points IS NULL
$$;

CREATE FUNCTION platform_event(payload json) RETURNS void LANGUAGE sql SET search_path FROM CURRENT AS $$
    INSERT INTO core_outbox(event_id,kind,payload_json,created_at)
    VALUES(replace(gen_random_uuid()::text,'-',''),'platform.task.v1',payload::text,unixepoch())
$$;

CREATE FUNCTION platform_task_event() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE t record;
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM release_platform_claims(OLD.desk,OLD.id,OLD.task_rev,OLD.statement_sha256);
        PERFORM platform_event(json_build_object('gap',OLD.id,'old_desk',OLD.desk,'old_rev',OLD.task_rev,
                                                 'old_sha',OLD.statement_sha256));
        RETURN NULL;
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF (OLD.desk,OLD.visibility,OLD.status) IS NOT DISTINCT FROM (NEW.desk,NEW.visibility,NEW.status) THEN
            RETURN NULL;
        END IF;
        IF OLD.closing_event IS NOT NULL THEN
            RAISE EXCEPTION 'task transition pending' USING ERRCODE='23514';
        END IF;
        IF OLD.desk<>NEW.desk OR OLD.visibility<>NEW.visibility OR OLD.status='closed' OR NEW.status='closed' THEN
            UPDATE tasks SET task_rev=task_rev+1 WHERE id=NEW.id;
        END IF;
        IF OLD.desk<>NEW.desk OR NEW.visibility<>'public' OR NEW.status='closed' THEN
            PERFORM release_platform_claims(OLD.desk,OLD.id,OLD.task_rev,OLD.statement_sha256);
        END IF;
    END IF;
    INSERT INTO goldbach_task_openings(desk,gap,opened_at) VALUES(NEW.desk,NEW.id,NEW.opened_at)
        ON CONFLICT DO NOTHING;
    SELECT * INTO STRICT t FROM lifecycle_tasks WHERE desk=NEW.desk AND id=NEW.id;
    IF TG_OP='INSERT' THEN
        PERFORM platform_event(json_build_object('gap',t.id,'desk',t.desk,'rev',
            coalesce((SELECT task_rev FROM lifecycle_cut_tasks WHERE desk=t.desk AND id=t.id),t.task_rev),
            'sha',t.statement_sha256,'status',t.status));
    ELSE
        PERFORM platform_event(json_build_object('gap',t.id,'old_desk',OLD.desk,'old_rev',OLD.task_rev,
            'old_sha',OLD.statement_sha256,'desk',t.desk,'rev',t.task_rev,'sha',t.statement_sha256,'status',t.status));
    END IF;
    RETURN NULL;
END $$;

CREATE TRIGGER platform_task_changed AFTER INSERT OR DELETE OR UPDATE OF desk,visibility,status ON tasks
    FOR EACH ROW WHEN (current_setting('goldbach.platform_writer',true)='on') EXECUTE FUNCTION platform_task_event();

CREATE FUNCTION platform_task_opened_at_event() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
    INSERT INTO goldbach_task_openings(desk,gap,opened_at) VALUES(NEW.desk,NEW.id,NEW.opened_at)
        ON CONFLICT(desk,gap) DO UPDATE SET opened_at=excluded.opened_at;
    RETURN NULL;
END $$;

CREATE TRIGGER platform_task_opened_at AFTER UPDATE OF opened_at ON tasks
    FOR EACH ROW WHEN (OLD.opened_at IS DISTINCT FROM NEW.opened_at AND current_setting('goldbach.platform_writer',true)='on')
    EXECUTE FUNCTION platform_task_opened_at_event();

CREATE FUNCTION platform_desk_event() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE t record;
BEGIN
    IF EXISTS (SELECT 1 FROM lifecycle_tasks WHERE desk=NEW.slug AND closing_event IS NOT NULL) THEN
        RAISE EXCEPTION 'desk transition pending' USING ERRCODE='23514';
    END IF;
    FOR t IN SELECT * FROM lifecycle_tasks WHERE desk=NEW.slug LOOP
        PERFORM platform_event(json_build_object('gap',t.id,'old_desk',t.desk,'old_rev',t.task_rev,'old_sha',t.statement_sha256,
            'desk',t.desk,'rev',t.task_rev+1,'sha',t.statement_sha256,'status',t.status,'source',t.source));
        PERFORM release_platform_claims(t.desk,t.id,t.task_rev,t.statement_sha256);
    END LOOP;
    UPDATE lifecycle_cut_tasks SET task_rev=task_rev+1 WHERE desk=NEW.slug;
    UPDATE tasks SET task_rev=task_rev+1 WHERE desk=NEW.slug;
    RETURN NULL;
END $$;

CREATE TRIGGER platform_desk_visibility AFTER UPDATE OF visibility ON desks FOR EACH ROW
    WHEN (OLD.visibility<>NEW.visibility AND current_setting('goldbach.platform_writer',true)='on')
    EXECUTE FUNCTION platform_desk_event();
