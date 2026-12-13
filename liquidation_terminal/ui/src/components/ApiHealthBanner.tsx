import React, { useSyncExternalStore } from "react";
import { getApiIssues, subscribeApiHealth } from "../services/terminalApi";
import { loadAll, retryZ2Sync } from "../services/wsManager";

export function ApiHealthBanner() {
  const issues = useSyncExternalStore(subscribeApiHealth, getApiIssues);
  if (!issues.length) return null;
  return <details className="api-health-banner" role="status">
    <summary>Data APIs degraded · {issues.length} unavailable or cached · live price WebSocket status does not verify chart or analytics data</summary>
    <p>Empty panels do not confirm zero events while their API is unavailable. Last received values may be retained.</p>
    <ul>{issues.map(({ endpoint, message }) => <li key={endpoint}><code>{endpoint}</code>: {message}</li>)}</ul>
    <button className="shell-button" onClick={() => { void retryZ2Sync(); void loadAll(true); }}>Retry data APIs</button>
  </details>;
}
