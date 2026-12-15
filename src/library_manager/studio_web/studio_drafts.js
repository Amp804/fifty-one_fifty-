'use strict';

// Browser working selections. Each write transaction merges the latest membership
// so two open Studio tabs can add files without losing the other tab's edits.
const StudioDrafts = (() => {
  function transact(profile, mode, action) {
    return new Promise((resolve, reject) => {
      const open = indexedDB.open('fifty-one-fifty:drafts:' + profile, 1);
      open.onupgradeneeded = () => open.result.createObjectStore('drafts', {keyPath: 'name'});
      open.onerror = () => reject(open.error);
      open.onsuccess = () => {
        const db = open.result;
        const tx = db.transaction('drafts', mode);
        let result, failure;
        tx.oncomplete = () => { db.close(); resolve(result); };
        tx.onabort = () => { db.close(); reject(failure || tx.error || new Error('Draft storage unavailable.')); };
        action(tx.objectStore('drafts'), value => { result = value; }, message => {
          failure = new Error(message);
          tx.abort();
        });
      };
    });
  }

  function member(row) {
    return {file_id: row.file_id, asset_id: row.asset_id, root_name: row.root_name, relative_path: row.relative_path};
  }

  function matches(reference, row) {
    if (!row || row.file_id !== reference.file_id) return false;
    if (reference.asset_id) return reference.asset_id === row.asset_id;
    return reference.root_name === row.root_name && reference.relative_path === row.relative_path;
  }

  function list(profile) {
    return transact(profile, 'readonly', (store, done) => {
      const read = store.openCursor();
      const drafts = [];
      read.onsuccess = () => {
        const cursor = read.result;
        if (!cursor) { done(drafts); return; }
        drafts.push({name: cursor.value.name, count: cursor.value.members.length});
        cursor.continue();
      };
    });
  }

  function get(profile, name) {
    return transact(profile, 'readonly', (store, done) => {
      const read = store.get(name);
      read.onsuccess = () => done(read.result);
    });
  }

  function add(profile, name, files) {
    return transact(profile, 'readwrite', (store, done, fail) => {
      const read = store.get(name);
      read.onsuccess = () => {
        const draft = read.result || {name, members: []};
        const existing = new Map(draft.members.map(ref => [ref.file_id, ref]));
        for (const ref of files) {
          const prior = existing.get(ref.file_id);
          if (prior && !matches(prior, ref)) {
            fail('This file ID conflicts with a previously saved member. Choose a new draft name.');
            return;
          }
          if (!prior || ref.asset_id) existing.set(ref.file_id, ref);
        }
        if (existing.size > 5000) { fail('A browser draft holds up to 5,000 photos.'); return; }
        draft.members = [...existing.values()];
        store.put(draft);
        done(draft);
      };
    });
  }
  function remove(profile, name, ref) {
    return transact(profile, 'readwrite', (store, done, fail) => {
      const read = store.get(name);
      read.onsuccess = () => {
        const draft = read.result;
        if (!draft) { fail('This draft is unavailable.'); return; }
        draft.members = draft.members.filter(item => !matches(ref, item));
        store.put(draft);
        done(draft.members.length);
      };
    });
  }
  return {member, matches, list, get, add, remove};
})();
