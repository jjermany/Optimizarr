import { describe, expect, it } from 'vitest';

import { buildFileRows } from './fileRows';
import { fileLifecycle } from './lifecycle';
import { removalMessage, removeHistoryConfirm, resolveRowAction } from './rowActions';

const path = '/m/Dune (2021).mkv';
const job = (status, extra = {}) => ({ id: 1, status, source_path: path, library_id: 1, ...extra });
const download = (status, extra = {}) => ({ id: 2, status, source_file_path: path, library_id: 1, ...extra });
const rowOf = (jobs, downloads = []) => [...buildFileRows(jobs, downloads).values()][0];
const inClient = { download_hash: 'abc', client_type: 'sabnzbd', progress_percent: 40 };

describe('resolveRowAction', () => {
  it('starts a paused encode at once, whoever paused it', () => {
    for (const status of ['paused', 'paused_schedule']) {
      expect(resolveRowAction('resume', rowOf([job(status)])).command).toEqual({ type: 'job', action: 'start', id: 1 });
    }
  });

  it('pauses what the row is on: the download, not an encode of the same file', () => {
    const downloading = rowOf([job('queued')], [download('downloading', inClient)]);
    expect(resolveRowAction('pause', downloading).command).toEqual({ type: 'pauseDownload', action: 'pause', id: 2 });
    expect(resolveRowAction('resume', rowOf([], [download('paused', inClient)])).command).toEqual({ type: 'pauseDownload', action: 'resume', id: 2 });
    expect(resolveRowAction('pause', rowOf([job('running')])).command).toEqual({ type: 'job', action: 'pause', id: 1 });
  });

  it('confirms a stop and offers the search only in a download library', () => {
    const row = rowOf([job('running', { progress_percent: 42 })]);
    const { confirm } = resolveRowAction('stop', row, { downloadEnabled: true });
    expect(confirm.lines[0]).toBe('The part encoded so far (42%) is deleted.');
    expect(confirm.choices.map((choice) => [choice.label, choice.command.action])).toEqual([
      ['Stop encode', 'abort'],
      ['Stop and search for a download', 'discard'],
    ]);
    expect(resolveRowAction('stop', row).confirm.choices[1].label).toBe('Stop and start over');
  });

  it('names the client when a download is stopped, and only touches open records', () => {
    const { confirm } = resolveRowAction('stop', rowOf([job('cancelled')], [download('downloading', inClient)]));
    expect(confirm.lines[0]).toMatch(/deleted from SABnzbd/);
    expect(confirm.choices[0].command).toEqual({ type: 'removeFile', jobIds: [], downloadIds: [2], stopInClient: true });
    expect(confirm.choices[1].command.stopInClient).toBeUndefined();
  });

  it('retries a search without asking, but asks before dropping a download', () => {
    expect(resolveRowAction('retry', rowOf([], [download('searching')])).command).toEqual({ type: 'searchAgain', id: 2 });
    expect(resolveRowAction('retry', rowOf([], [download('failed')])).command).toEqual({ type: 'retryDownload', id: 2 });
    expect(resolveRowAction('retry', rowOf([], [download('downloading', inClient)])).confirm.lines[0]).toMatch(/files are deleted from SABnzbd/);
  });

  it('asks before deleting an imported file, and not when it is already gone', () => {
    const complete = rowOf([], [download('complete', { imported_file_path: '/m/new.mkv' })]);
    expect(resolveRowAction('retry', complete).confirm.lines[0]).toContain('/m/new.mkv');
    expect(resolveRowAction('remove', complete).confirm.choices.map((choice) => choice.command.type)).toEqual(['removeFile', 'deleteFile']);
    expect(resolveRowAction('retry', rowOf([], [download('file_deleted')])).command).toEqual({ type: 'deleteFile', id: 2, retry: true });
  });

  it('maps retry onto what each encode state needs', () => {
    expect(resolveRowAction('retry', rowOf([job('failed')])).command.action).toBe('retry');
    expect(resolveRowAction('retry', rowOf([job('interrupted')])).command.action).toBe('requeue');
    expect(resolveRowAction('retry', rowOf([job('queued')], [download('waiting_encode')])).command).toEqual({ type: 'searchAgain', id: 2 });
    expect(resolveRowAction('retry', rowOf([], [download('waiting_encode')])).command).toEqual({ type: 'searchAgain', id: 2 });
  });

  it('removes every record of the file, and the held download from its client', () => {
    expect(resolveRowAction('remove', rowOf([job('queued')])).confirm.choices[0].command).toEqual({ type: 'removeFile', jobIds: [1], downloadIds: [] });
    const held = rowOf([job('cancelled')], [download('needs_review', inClient)]);
    expect(resolveRowAction('remove', held).confirm.choices[0].command).toEqual({ type: 'removeFile', jobIds: [1], downloadIds: [2], stopInClient: true });
    expect(resolveRowAction('retry', held).confirm.choices[0].command).toEqual({ type: 'review', action: 'retry', id: 2 });
    expect(resolveRowAction('encode', held).confirm.choices[0].command).toEqual({ type: 'review', action: 'fallback', id: 2 });
  });

  it('offers to delete an ended download from its client as well', () => {
    for (const status of ['failed', 'timed_out']) {
      const { confirm } = resolveRowAction('remove', rowOf([job('cancelled')], [download(status, { ...inClient, client_type: 'qbittorrent' })]));
      expect(confirm.choices).toEqual([
        { label: 'Remove and delete download', variant: 'danger', command: { type: 'removeFile', jobIds: [1], downloadIds: [2], deleteInClient: 2 } },
        { label: 'Remove', variant: 'secondary', command: { type: 'removeFile', jobIds: [1], downloadIds: [2] } },
      ]);
      const text = confirm.lines.join(' ');
      expect(text).toMatch(/finished, it stays in qBittorrent and keeps seeding; otherwise it is deleted there with its files, unless another app added it/);
      expect(text).not.toContain('does not remove the download');
    }
    expect(resolveRowAction('remove', rowOf([], [download('failed', inClient)])).confirm.lines.join(' ')).toMatch(/files are deleted from SABnzbd/);
  });

  it('does not offer that for an imported download or one that is not in a client', () => {
    const others = [
      download('failed'),
      download('failed', { ...inClient, imported_file_path: '/m/new.mkv' }),
      download('complete', { ...inClient, imported_file_path: '/m/new.mkv' }),
      download('file_deleted', inClient),
    ];
    for (const other of others) {
      for (const choice of resolveRowAction('remove', rowOf([], [other])).confirm.choices) expect(choice.command.deleteInClient).toBeUndefined();
    }
  });

  it('only says a download was deleted when it was', () => {
    const torrent = download('failed', { client_type: 'qbittorrent' });
    expect(removalMessage('removed', torrent)).toBe('Removed from the list and deleted from qBittorrent.');
    expect(removalMessage('finished', torrent)).toMatch(/has finished, so it stays in qBittorrent/);
    expect(removalMessage('left', torrent)).toMatch(/left in qBittorrent/);
    expect(removalMessage('gone', torrent)).toMatch(/no longer in qBittorrent/);
    expect(removalMessage(null, undefined)).toBe('Removed from the list.');
  });

  it('empties History with or without deleting the failed downloads', () => {
    const runs = [];
    const onPurgeHistory = (ids) => runs.push(ids);
    const both = removeHistoryConfirm({ historyTotal: 3, failedCount: 2, deletableIds: [2, 5], onPurgeHistory });
    expect(both.choices.map((choice) => [choice.label, choice.variant])).toEqual([
      ['Remove all and delete failed downloads', 'danger'], ['Remove all', 'secondary'],
    ]);
    expect(both.lines.join(' ')).toMatch(/also deletes 2 failed downloads there with the files. Torrents that have finished keep seeding/);
    both.choices.forEach((choice) => choice.command.run());
    expect(runs).toEqual([[2, 5], []]);
    const plain = removeHistoryConfirm({ historyTotal: 1, failedCount: 0, deletableIds: [], onPurgeHistory });
    expect(plain.title).toBe('Remove 1 finished file?');
    expect(plain.choices.map((choice) => choice.label)).toEqual(['Remove all']);
  });

  it('never deletes without asking, and handles every button any state offers', () => {
    const rows = [
      ...['queued', 'starting', 'preflight', 'running', 'aborting', 'paused', 'paused_schedule', 'interrupted', 'failed', 'cancelled', 'skipped', 'complete']
        .flatMap((status) => [rowOf([job(status)]), rowOf([job(status)], [download('waiting_encode')])]),
      ...['pending', 'checking', 'searching', 'queued', 'paused', 'downloading', 'repairing', 'unpacking', 'moving', 'stalled', 'importing', 'needs_review', 'waiting_encode', 'complete', 'file_deleted', 'failed', 'timed_out']
        .map((status) => rowOf([], [download(status, { ...inClient, manual_search: true, imported_file_path: '/m/new.mkv' })])),
    ];
    for (const row of rows) {
      for (const downloadEnabled of [false, true]) {
        for (const { key } of fileLifecycle({ ...row, downloadEnabled }).actions) {
          const resolved = resolveRowAction(key, row, { downloadEnabled });
          expect(resolved.command ?? resolved.confirm, `${key} on ${row.sortItem.status}`).toBeTruthy();
          if (['stop', 'remove'].includes(key)) expect(resolved.confirm.choices.length).toBeGreaterThan(0);
        }
      }
    }
  });
});
