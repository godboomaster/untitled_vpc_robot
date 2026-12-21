import { useEffect, useId, useState } from 'react';
import { api, type RobotAction, type RobotConfig, type RobotIdleSettings, type RobotView } from '../../virtual-persona-core/desktop/src/api';
import { t, type TextKey } from '../../virtual-persona-core/desktop/src/i18n';

const actions: [RobotAction, TextKey][] = [
  ['enable', 'robotEnable'],
  ['project', 'robotProject'],
  ['stop', 'robotStop'],
  ['poweroff', 'robotPoweroff'],
];

export default function RobotPanel({ view, refresh }: { view: RobotView; refresh: () => Promise<void> }) {
  const [editing, setEditing] = useState(false);
  const [config, setConfig] = useState<RobotConfig>(view.config);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [idle, setIdle] = useState<RobotIdleSettings>(view.idleSettings ?? { intervalMinutes: 2, probabilityPercent: 50 });
  const [idleDirty, setIdleDirty] = useState(false);
  const [idleSaved, setIdleSaved] = useState(false);
  const [idleSaving, setIdleSaving] = useState(false);
  const idleId = useId();
  const powerState = view.powerState ?? 'unknown';
  const powerStopped = powerState === 'off' || powerState === 'shutting_down';
  const idleLoaded = view.idleSettings !== null;
  const idleOffline = !powerStopped && (view.service === 'unreachable' || !!view.sshError);
  const idleAvailable = idleLoaded && !idleOffline && !powerStopped;
  const idleChanged = idleDirty && (idle.intervalMinutes !== view.idleSettings?.intervalMinutes
    || idle.probabilityPercent !== view.idleSettings?.probabilityPercent);
  const idleValid = Number.isInteger(idle.intervalMinutes) && idle.intervalMinutes >= 1 && idle.intervalMinutes <= 1440
    && Number.isInteger(idle.probabilityPercent) && idle.probabilityPercent >= 0 && idle.probabilityPercent <= 100;
  const idleBadge = powerState === 'off' ? 'robotIdleOff' : powerState === 'shutting_down' ? 'robotIdleShutting' : idleOffline ? 'robotIdleOffline' : !idleLoaded ? 'robotIdleLoading'
    : idleSaving ? 'robotIdleSaving' : idleChanged ? 'robotIdleUnsaved' : idleSaved ? 'robotIdleSaved' : 'robotIdleReady';
  const busy = view.busy || pending;
  useEffect(() => { if (powerStopped) setError(null); }, [powerStopped]);
  useEffect(() => {
    if (!idleDirty && view.idleSettings) setIdle(view.idleSettings);
  }, [idleDirty, view.idleSettings?.intervalMinutes, view.idleSettings?.probabilityPercent]);
  useEffect(() => {
    setIdleDirty(false);
    setIdleSaved(false);
  }, [view.config.host, view.config.user, view.config.port]);
  const changeIdle = (next: RobotIdleSettings) => {
    setIdle(next);
    setIdleDirty(true);
    setIdleSaved(false);
  };
  const saveIdle = async (event: React.FormEvent) => {
    event.preventDefault();
    setPending(true);
    setError(null);
    setIdleSaved(false);
    setIdleSaving(true);
    try {
      const result = await api.robotIdleSave(idle);
      if (result.idleSettings) setIdle(result.idleSettings);
      setIdleDirty(false);
      setIdleSaved(true);
      await refresh();
    } catch (e) {
      setError(String(e));
    } finally {
      setPending(false);
      setIdleSaving(false);
    }
  };
  const status = view.busy && view.action
    ? t('robotWorking', { action: t(actions.find(([action]) => action === view.action)![1]) })
    : view.shutdownRequested ? t('robotShutdownRequested') : t(`robotService_${view.service}`);

  const run = async (action: RobotAction) => {
    setPending(true);
    setError(null);
    try {
      await api.robotAction(action);
      await refresh();
    } catch (e) {
      setError(String(e));
    } finally {
      setPending(false);
    }
  };

  const save = async (event: React.FormEvent) => {
    event.preventDefault();
    setPending(true);
    setError(null);
    try {
      const result = await api.robotSave(config);
      setConfig(result.config);
      setEditing(false);
      await refresh();
    } catch (e) {
      setError(String(e));
    } finally {
      setPending(false);
    }
  };

  return (
    <section className="block robot-block">
      <div className="block-head">
        <h2>{t('robotTitle')}</h2>
        <button className="link" disabled={busy} onClick={() => {
          setConfig(view.config);
          setError(null);
          setEditing(!editing);
        }}>{editing ? t('back') : t('robotConnection')}</button>
      </div>
      {editing ? (
        <form className="form" onSubmit={save}>
          <fieldset disabled={busy}>
            <label className="field">
              <span>{t('robotHost')}</span>
              <input required value={config.host} onChange={(e) => setConfig({ ...config, host: e.target.value })} spellCheck={false} />
            </label>
            <label className="field">
              <span>{t('robotUser')}</span>
              <input required value={config.user} onChange={(e) => setConfig({ ...config, user: e.target.value })} spellCheck={false} />
            </label>
            <label className="field">
              <span>{t('robotPort')}</span>
              <input required type="number" min={1} max={65535} value={config.port} onChange={(e) => setConfig({ ...config, port: Number(e.target.value) })} />
            </label>
            <label className="field">
              <span>{t('robotKey')}</span>
              <input value={config.identityFile} placeholder={t('robotKeyAuto')} onChange={(e) => setConfig({ ...config, identityFile: e.target.value })} spellCheck={false} />
            </label>
            <label className="field">
              <span>{t('robotDevice')}</span>
              <input required value={config.deviceId} onChange={(e) => setConfig({ ...config, deviceId: e.target.value })} spellCheck={false} />
            </label>
            <button className="btn btn-primary" type="submit">{t('save')}</button>
          </fieldset>
        </form>
      ) : (
        <>
          <div className="hint">{view.config.user}@{view.config.host}:{view.config.port}</div>
          <div className="robot-power-status" data-state={powerState} role="status" aria-live="polite">
            <span className="robot-power-symbol" aria-hidden="true">⏻</span>
            <div>
              <strong>{t(`robotPower_${powerState}`)}</strong>
              <p>{powerState === 'off' ? t('robotPowerOffHint') : powerState === 'shutting_down' ? t('robotPowerShuttingHint')
                : powerState === 'unknown' ? t('robotPowerUnknownHint') : status}</p>
            </div>
          </div>
          {!powerStopped && <div className="hint">{t(view.connected === null ? 'robotCoreUnknown' : view.connected ? 'robotConnected' : 'robotDisconnected')}</div>}
          <div className="robot-actions">
            {actions.map(([action, key]) => (
              <button key={action} className={`btn${action === 'project' ? ' btn-primary' : ''}`} disabled={busy || powerStopped} onClick={() => run(action)}>
                {t(key)}
              </button>
            ))}
          </div>
          {powerStopped ? <div className="hint">{t('robotPowerWakeHint')}</div> : <>
            <div className="hint">{t('robotPowerHint')}</div>
            <div className="hint">{t('robotProjectHint')}</div>
          </>}
          <form className="robot-idle" onSubmit={saveIdle} aria-labelledby={`${idleId}-title`}>
            <div className="robot-idle-head">
              <h3 id={`${idleId}-title`}>{t('robotIdleTitle')}</h3>
              <span className="robot-idle-badge" data-state={powerStopped ? 'loading' : idleOffline ? 'offline' : idleChanged ? 'changed' : idleLoaded ? 'ready' : 'loading'} role="status">
                {t(idleBadge)}
              </span>
            </div>
            {idleOffline && <p className="robot-idle-notice">{t(view.connected === true ? 'robotIdleCoreOnlineHint' : 'robotIdleOfflineHint')}</p>}
            <fieldset disabled={busy || !idleLoaded || powerStopped}>
              <div className="robot-idle-setting">
                <div className="robot-idle-row">
                  <label htmlFor={`${idleId}-interval`}>{t('robotIdleInterval')}</label>
                  <div className="robot-idle-number">
                    <input id={`${idleId}-interval`} required type="number" inputMode="numeric" min={1} max={1440} step={1}
                      placeholder="—" value={idleLoaded ? idle.intervalMinutes || '' : ''}
                      onChange={(e) => changeIdle({ ...idle, intervalMinutes: Number(e.target.value) })} />
                    <span aria-hidden="true">{t('robotIdleMinute')}</span>
                  </div>
                </div>
                <div className="robot-idle-presets" role="group" aria-label={t('robotIdleInterval')}>
                  {[1, 2, 5, 10].map((minutes) => (
                    <button key={minutes} type="button" aria-pressed={idleLoaded && idle.intervalMinutes === minutes}
                      onClick={() => changeIdle({ ...idle, intervalMinutes: minutes })}>
                      {minutes} {t('robotIdleMinute')}
                    </button>
                  ))}
                </div>
              </div>
              <div className="robot-idle-setting">
                <div className="robot-idle-row">
                  <label htmlFor={`${idleId}-chance`}>{t('robotIdleChance')}</label>
                  <div className="robot-idle-number">
                    <input id={`${idleId}-chance`} required type="number" inputMode="numeric" min={0} max={100} step={1}
                      placeholder="—" value={idleLoaded ? idle.probabilityPercent : ''}
                      onChange={(e) => changeIdle({ ...idle, probabilityPercent: Number(e.target.value) })} />
                    <span aria-hidden="true">%</span>
                  </div>
                </div>
                <input className="robot-idle-range" type="range" min={0} max={100} step={1}
                  aria-label={t('robotIdleChanceSlider')} aria-valuetext={`${idle.probabilityPercent}%`}
                  value={Math.max(0, Math.min(100, idle.probabilityPercent))}
                  style={{ '--idle-value': `${Math.max(0, Math.min(100, idle.probabilityPercent))}%` } as React.CSSProperties}
                  onChange={(e) => changeIdle({ ...idle, probabilityPercent: Number(e.target.value) })} />
                <div className="robot-idle-scale" aria-hidden="true">
                  <span>{t('robotIdleNever')}</span><span>{t('robotIdleAlways')}</span>
                </div>
              </div>
              <button className="btn btn-primary robot-idle-apply" type="submit" disabled={busy || !idleAvailable || !idleChanged || !idleValid}>
                {t(idleSaving ? 'robotIdleSaving' : 'robotIdleSave')}
              </button>
            </fieldset>
            <p className="robot-idle-caption">{t(powerStopped ? 'robotIdlePowerHint' : 'robotIdleHint')}</p>
            <details className="robot-idle-details">
              <summary>{t('robotIdleDetails')}</summary>
              <p>{t('robotIdleApplyHint')}</p>
            </details>
            {!powerStopped && view.idleError && <details className="robot-idle-details robot-idle-failure">
              <summary>{t('robotIdleReadError')}</summary>
              <div className="error" role="alert">{view.idleError}</div>
            </details>}
          </form>
        </>
      )}
      {!powerStopped && (error || view.error || view.sshError) && <div className="error" role="alert">{error || view.error || view.sshError}</div>}
    </section>
  );
}
