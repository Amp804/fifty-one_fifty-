'use strict';

const StudioBackup = (() => {
  async function request(path = '', method = 'GET', body) {
    const response = await fetch('/studio/backup' + path + '?profile=organization', {
      method, cache: 'no-store',
      headers: body ? {'Content-Type': 'application/json'} : {},
      body: body ? JSON.stringify(body) : undefined
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.detail || 'Backup service unavailable.');
    return result.data;
  }

  const date = timestamp => new Date(timestamp).toLocaleString();

  function init() {
    const section = document.getElementById('organization-backup');
    const status = section.querySelector('#backup-status');
    const list = section.querySelector('#backup-choice');
    const review = section.querySelector('#backup-review');
    const result = section.querySelector('#backup-restore');
    const form = section.querySelector('form');
    const now = section.querySelector('#backup-now');
    let working = false;
    section.hidden = false;

    function show(data, populate) {
      const message = data.last_success ? 'Last successful backup · ' + date(data.last_success) : 'No successful backup yet.';
      status.textContent = data.error ? message + ' ' + data.error : message;
      status.classList.toggle('error', Boolean(data.error));
      const selected = list.value;
      list.replaceChildren(...data.backups.map(item => new Option(date(item.created_at), item.id)));
      if (data.backups.some(item => item.id === selected)) list.value = selected;
      review.disabled = !list.value;
      section.querySelector('#backup-retention').textContent =
        data.retention_candidates + ' outside retention. Automatic deletion disabled.';
      if (populate) {
        for (const [name, value] of Object.entries(data.policy)) form.elements.namedItem(name).value = value;
      }
    }

    async function action(button, task) {
      if (working) return;
      working = true;
      button.disabled = true;
      try { await task(); }
      catch (error) {
        status.textContent = error.message;
        status.classList.add('error');
      }
      finally { working = false; button.disabled = button === review && !list.value; }
    }

    section.addEventListener('toggle', () => {
      if (section.open) action(now, async () => show(await request(), true));
    });
    window.setInterval(() => {
      if (section.open && !working) action(now, async () => show(await request(), false));
    }, 30000);
    list.onchange = () => { result.hidden = true; };
    now.onclick = () => action(now, async () => {
      status.textContent = 'Checking for changes and verifying backup…';
      const data = await request('/now', 'POST');
      show(data, false);
      if (!data.error) status.textContent += data.outcome.created ? ' Backup saved.' : ' A verified backup already covers this state.';
    });
    form.onsubmit = event => {
      event.preventDefault();
      action(form.querySelector('button'), async () => {
        const values = Object.fromEntries(new FormData(form));
        for (const key of Object.keys(values)) if (key !== 'secondary') values[key] = Number(values[key]);
        await request('/policy', 'PUT', values);
        show(await request(), false);
        status.textContent += ' Backup options saved.';
      });
    };
    review.onclick = () => action(review, async () => {
      const id = list.value;
      result.hidden = true;
      const item = await request('/review/' + encodeURIComponent(id), 'POST');
      const summary = document.createElement('p');
      summary.textContent = 'Verified snapshot from ' + date(item.created_at) +
        '. Close the Studio launcher before restoring. The previous database generation is kept.';
      const command = document.createElement('input');
      command.readOnly = true;
      command.setAttribute('aria-label', 'Restore review command');
      command.value = 'tools\\launch_studio_workspace.bat --restore ' + item.id;
      const instructions = document.createElement('p');
      instructions.textContent = 'Run this command from the checkout. The launcher shows the confirmation to add after reviewing the backup.';
      result.replaceChildren(summary, instructions, command);
      result.hidden = false;
      command.focus();
      command.select();
    });
  }

  return { init };
})();
