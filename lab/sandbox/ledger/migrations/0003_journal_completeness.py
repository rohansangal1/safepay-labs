"""Close two gaps in the database-level ledger guarantees of 0002.

- Entries can only be added to a journal transaction in the database transaction that created it.
  Before, a balanced pair inserted later into an old journal transaction passed the balance check.
  The journal row's insert records its id in a transaction-local setting (`ledger.open_journals`,
  set with `set_config(..., true)`, so it ends with the transaction and is undone with a rolled-back
  savepoint); an entry whose journal transaction isn't listed there is refused.
- A journal transaction must have at least two entries when its database transaction commits.
  Before, a header with no entries could commit (`check_ledger` reported it afterwards). This is a
  constraint trigger on the header, deferred to commit. `post()` keeps it deferred even under
  `SET CONSTRAINTS ALL IMMEDIATE`, as the header necessarily exists before its entries.
"""

from django.db import migrations

FORWARD = """
CREATE FUNCTION ledger_journal_opened() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM set_config(
        'ledger.open_journals',
        COALESCE(current_setting('ledger.open_journals', true), '') || ',' || NEW.id || ',',
        true
    );
    RETURN NULL;
END
$$;

CREATE TRIGGER ledger_journaltransaction_opened
    AFTER INSERT ON ledger_journaltransaction
    FOR EACH ROW EXECUTE FUNCTION ledger_journal_opened();

CREATE FUNCTION ledger_entry_journal_open() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF position(',' || NEW.transaction_id || ','
                IN COALESCE(current_setting('ledger.open_journals', true), '')) = 0 THEN
        RAISE EXCEPTION 'journal transaction % was committed earlier; it takes no new entries',
            NEW.transaction_id
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER ledger_entry_journal_open
    BEFORE INSERT ON ledger_entry
    FOR EACH ROW EXECUTE FUNCTION ledger_entry_journal_open();

CREATE FUNCTION ledger_journal_complete() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    n integer;
BEGIN
    SELECT count(*) INTO n FROM ledger_entry WHERE transaction_id = NEW.id;
    IF n < 2 THEN
        RAISE EXCEPTION 'journal transaction % has % entries; it needs at least two', NEW.id, n
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END
$$;

CREATE CONSTRAINT TRIGGER ledger_journal_complete
    AFTER INSERT ON ledger_journaltransaction
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_journal_complete();
"""

BACKWARD = """
DROP TRIGGER IF EXISTS ledger_journal_complete ON ledger_journaltransaction;
DROP FUNCTION IF EXISTS ledger_journal_complete();
DROP TRIGGER IF EXISTS ledger_entry_journal_open ON ledger_entry;
DROP FUNCTION IF EXISTS ledger_entry_journal_open();
DROP TRIGGER IF EXISTS ledger_journaltransaction_opened ON ledger_journaltransaction;
DROP FUNCTION IF EXISTS ledger_journal_opened();
"""


class Migration(migrations.Migration):
    dependencies = [("ledger", "0002_ledger_triggers")]
    operations = [migrations.RunSQL(FORWARD, BACKWARD)]
