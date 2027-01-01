import { FieldGrid, NumberField, SettingsSection, TestRow, TextField, ToggleField, UnavailableSection } from './fields';

export default function DownloadsTab({ form }) {
  const prowlarr = form.fields('prowlarr');
  const qbt = form.fields('qbittorrent');
  const sab = form.fields('sabnzbd');
  const seeding = form.fields('seeding');
  const strikes = form.fields('strikes');

  return (
    <>
      <p className="max-w-3xl text-body text-fg-secondary">
        Prowlarr finds a release, qBittorrent or SABnzbd downloads it, and the rules at the bottom tidy up torrents.
      </p>

      {form.available('prowlarr') ? (
        <SettingsSection title="Search: Prowlarr" saveLabel="Save Prowlarr" section={form.section('prowlarr')}>
          <ToggleField
            label="Enable Prowlarr"
            hint="Search Prowlarr indexers for pre-encoded releases instead of transcoding."
            {...prowlarr.bind('enabled')}
          />
          <FieldGrid>
            <TextField
              label="Prowlarr Host"
              hint="Protocol, hostname and port, e.g. http://192.168.1.100:9696"
              placeholder="http://localhost:9696"
              {...prowlarr.input('host')}
            />
            <TextField
              label="API Key"
              hint="Found in Prowlarr → Settings → General → API Key"
              type="password"
              autoComplete="off"
              placeholder="xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
              {...prowlarr.input('api_key')}
            />
          </FieldGrid>
          <TestRow {...form.test('prowlarr')} label="Test Connection" busyLabel="Testing…" />
        </SettingsSection>
      ) : <UnavailableSection title="Search: Prowlarr" />}

      {form.available('qbittorrent') ? (
        <SettingsSection title="Torrent Client: qBittorrent" saveLabel="Save qBittorrent" section={form.section('qbittorrent')}>
          <ToggleField
            label="Enable qBittorrent"
            hint={'Used for torrent releases from Prowlarr. New torrents use the category below. Optimizarr removes its temporary tag after confirming the download. They seed under qBittorrent\'s own rules after import. Needs qBittorrent 4.3.2 or newer.'}
            {...qbt.bind('enabled')}
          />
          <FieldGrid>
            <TextField
              label="Host"
              hint="Protocol and hostname, e.g. http://192.168.1.100"
              placeholder="http://localhost"
              {...qbt.input('host')}
            />
            <NumberField label="Port" min={1} max={65535} {...qbt.input('port')} />
            <TextField label="Username" autoComplete="off" placeholder="admin" {...qbt.input('username')} />
            <TextField label="Password" type="password" autoComplete="off" placeholder="••••••••" {...qbt.input('password')} />
          </FieldGrid>
          <TestRow {...form.test('qbittorrent')} label="Test Connection" busyLabel="Testing…" />
          <FieldGrid>
            <NumberField
              label="Automatic Download Retries"
              hint="Number of alternative torrent releases to try after an incomplete download fails. 0 disables retries; maximum 20. A retry never removes a torrent that is seeding."
              min={0}
              max={20}
              {...qbt.input('max_download_retries')}
            />
            <TextField
              label="Category"
              hint="Set on torrents Optimizarr adds; created in qBittorrent if missing. Changing it only affects new downloads."
              placeholder="optimizarr"
              {...qbt.input('category')}
            />
          </FieldGrid>
        </SettingsSection>
      ) : <UnavailableSection title="Torrent Client: qBittorrent" />}

      {form.available('sabnzbd') ? (
        <SettingsSection title="Usenet Client: SABnzbd" saveLabel="Save SABnzbd" section={form.section('sabnzbd')}>
          <ToggleField
            label="Enable SABnzbd"
            hint="Used for usenet/NZB releases from Prowlarr. History entry is automatically removed from SABnzbd after a successful import."
            {...sab.bind('enabled')}
          />
          <FieldGrid>
            <TextField
              label="Host"
              hint="Protocol and hostname, e.g. http://192.168.1.100"
              placeholder="http://localhost"
              {...sab.input('host')}
            />
            <NumberField label="Port" min={1} max={65535} {...sab.input('port')} />
            <TextField
              label="API Key"
              hint="Found in SABnzbd → Config → General → API Key"
              type="password"
              autoComplete="off"
              placeholder="xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
              {...sab.input('api_key')}
            />
          </FieldGrid>
          <TestRow {...form.test('sabnzbd')} label="Test Connection" busyLabel="Testing…" />
          <FieldGrid>
            <NumberField
              label="Automatic Download Retries"
              hint="Number of alternative SAB releases to try after a failed or rejected download. 0 disables retries; maximum 20."
              min={0}
              max={20}
              {...sab.input('max_download_retries')}
            />
            <TextField
              label="Category"
              hint="Set on downloads Optimizarr adds. The category must already exist in SABnzbd. Changing it only affects new downloads."
              placeholder="optimizarr"
              {...sab.input('category')}
            />
          </FieldGrid>
          <p className="text-meta text-fg-secondary">Finished downloads are removed from SABnzbd automatically after import.</p>
        </SettingsSection>
      ) : <UnavailableSection title="Usenet Client: SABnzbd" />}

      {form.available('seeding') ? (
        <SettingsSection
          title="Cleanup: Finished Torrents"
          description="What happens to a torrent after its file is in your library and it has finished seeding."
          saveLabel="Save Finished Torrents"
          section={form.section('seeding')}
        >
          <ToggleField
            label="Remove completed"
            ariaLabel="Remove completed torrents"
            hint={'Removes the torrent and its files after qBittorrent reaches its seeding limit and stops it. Your library copy is kept. Only torrents Optimizarr added are removed. In qBittorrent, set the seeding limit action to "Stop torrent".'}
            {...seeding.bind('remove_completed')}
          />
        </SettingsSection>
      ) : <UnavailableSection title="Cleanup: Finished Torrents" />}

      <SettingsSection
        title="Cleanup: Stuck Torrents"
        description="Each check gives a stuck or slow torrent one strike. At the limit the torrent is removed from qBittorrent and Optimizarr looks for another release. Only torrents Optimizarr added are checked."
        saveLabel="Save Stuck Torrent Rules"
        section={form.section('strikes')}
      >
        <FieldGrid>
          <NumberField
            label="Check Interval (seconds)"
            hint="How often Optimizarr checks its torrents in qBittorrent."
            min={1}
            {...strikes.input('qbt_strike_check_interval_seconds')}
          />
          <NumberField
            label="Metadata Strikes"
            hint="Strikes before removing a torrent stuck downloading metadata, public or private. 0 disables this rule."
            min={0}
            {...strikes.input('qbt_metadata_max_strikes')}
          />
          <NumberField
            label="Stalled Strikes"
            hint="Strikes before removing a torrent, and its partial files, in a stalled or error state. 0 disables this rule."
            min={0}
            {...strikes.input('qbt_stalled_max_strikes')}
          />
          <NumberField
            label="Slow Speed (B/s)"
            hint="Torrents below this speed receive slow-download strikes. Set 0 to disable."
            min={0}
            {...strikes.input('qbt_slow_min_speed_bps')}
          />
          <NumberField
            label="Slow Strikes"
            hint="Strikes before removing a slow torrent and its partial files. 0 disables this rule."
            min={0}
            {...strikes.input('qbt_slow_max_strikes')}
          />
        </FieldGrid>
        <ToggleField
          label="Ignore Private Slow Torrents"
          hint="Private torrents still receive metadata and stalled strikes."
          {...strikes.bind('qbt_slow_ignore_private')}
        />
      </SettingsSection>
    </>
  );
}
