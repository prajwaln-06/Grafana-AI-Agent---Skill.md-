import { useEffect, useState } from "react";
import type { DashboardProposal, PanelIR } from "../types";
import { useAuth } from "./AuthGate";
import {
  approveProposal,
  executeProposal,
  modifyProposal,
  previewProposal,
  rejectProposal,
} from "../api";

type Props = {
  proposal: DashboardProposal;
};

const VIZ_OPTIONS = [
  { value: "gauge", label: "Gauge" },
  { value: "timeseries", label: "Time Series" },
  { value: "stat", label: "Stat" },
  { value: "barchart", label: "Bar Chart" },
  { value: "table", label: "Table" },
  { value: "logs", label: "Logs" },
  { value: "piechart", label: "Pie Chart" },
  { value: "histogram", label: "Histogram" },
  { value: "heatmap", label: "Heatmap" },
];

const TIME_RANGES = ["15m", "1h", "6h", "12h", "24h", "7d"];

export default function ProposalCard({ proposal: initialProposal }: Props) {
  let currentRole = "admin";
  let isObserver = false;
  try {
    const auth = useAuth();
    currentRole = (auth.principal?.role || "admin").toLowerCase();
    isObserver = currentRole === "observer";
  } catch {
    currentRole = "admin";
    isObserver = false;
  }

  const [proposal, setProposal] = useState<DashboardProposal>(initialProposal);
  const [ir, setIr] = useState<any>(
    initialProposal.ir || { name: "Observability Dashboard", panels: [] }
  );
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [successMessage, setSuccessMessage] = useState<string | null>(null);
  const [dashboardUrl, setDashboardUrl] = useState<string | null>(null);
  const [dismissed, setDismissed] = useState(false);

  useEffect(() => {
    setProposal(initialProposal);
    setIr(initialProposal.ir || { name: "Observability Dashboard", panels: [] });
    setError(null);
    setSuccessMessage(null);
  }, [initialProposal]);

  const panels: PanelIR[] = ir.panels || [];
  const availableTargets: string[] = ir.availableTargets || [];
  const currentTimeRange =
    ir.timeConfig?.from?.replace(/^now-/, "") ||
    ir.timeConfig?.range ||
    "24h";
  const currentTarget =
    panels[0]?.target?.value ||
    (availableTargets.length > 0 ? availableTargets[0] : "");

  // Update dashboard name
  const handleNameChange = (name: string) => {
    setIr((prev: any) => ({ ...prev, name }));
  };

  // Change time range across all panels and refresh previews
  const handleTimeRangeChange = async (timeRange: string) => {
    const updatedIr = {
      ...ir,
      timeConfig: {
        ...ir.timeConfig,
        from: `now-${timeRange}`,
        to: "now",
      },
    };
    setIr(updatedIr);
    await triggerPreviewRefresh(updatedIr);
  };

  // Change target host across all panels and refresh previews
  const handleTargetChange = async (target: string) => {
    const updatedPanels = (ir.panels || []).map((panel: PanelIR) => {
      const p = { ...panel };
      if (p.target?.label) {
        const label = p.target.label;
        p.target = { ...p.target, value: target };
        if (p.query) {
          p.query = p.query.replace(
            new RegExp(`${label}="[^"]+"`, "g"),
            `${label}="${target}"`
          );
        }
      }
      return p;
    });
    const updatedIr = { ...ir, panels: updatedPanels };
    setIr(updatedIr);
    await triggerPreviewRefresh(updatedIr);
  };

  // Update panel title
  const handlePanelTitleChange = (index: number, title: string) => {
    const updatedPanels = [...panels];
    updatedPanels[index] = { ...updatedPanels[index], title };
    setIr({ ...ir, panels: updatedPanels });
  };

  // Change visualization type on a panel
  const handleVisualizationChange = (index: number, vizType: string) => {
    const updatedPanels = [...panels];
    updatedPanels[index] = {
      ...updatedPanels[index],
      visualizationType: vizType,
    };
    setIr({ ...ir, panels: updatedPanels });
  };

  // Remove a panel from the proposal
  const handleRemovePanel = (index: number) => {
    const updatedPanels = panels.filter((_, i) => i !== index);
    setIr({ ...ir, panels: updatedPanels });
  };

  // Keep only one specific panel (select 1 out of 3)
  const handleKeepOnlyPanel = (index: number) => {
    const updatedPanels = [panels[index]];
    setIr({ ...ir, panels: updatedPanels });
  };

  // Toggle panel width between half (12) and full (24)
  const handleToggleWidth = (index: number) => {
    const updatedPanels = [...panels];
    const currentW = updatedPanels[index].size?.w || 12;
    const newW = currentW === 24 ? 12 : 24;
    updatedPanels[index] = {
      ...updatedPanels[index],
      size: { ...updatedPanels[index].size, w: newW },
    };
    setIr({ ...ir, panels: updatedPanels });
  };

  // Refresh live preview for all panels
  const triggerPreviewRefresh = async (currentIr: any) => {
    try {
      const panelIds = (currentIr.panels || []).map(
        (p: PanelIR, i: number) => p.id || `panel-${i + 1}`
      );
      const res = await previewProposal(proposal.proposalId, currentIr, panelIds);
      if (res?.ir) {
        setIr(res.ir);
      } else if (res?.panels) {
        const panelsList = res.panels;
        const mergedPanels = (currentIr.panels || []).map((panel: PanelIR) => {
          const fresh = panelsList.find(
            (item: any) => String(item.id) === String(panel.id)
          );
          return fresh || panel;
        });
        setIr({ ...currentIr, panels: mergedPanels });
      }
    } catch {
      // Best-effort live preview refresh
    }
  };

  // Save modified IR back to server
  const handleSaveModifications = async () => {
    if (isObserver) {
      setError("Role 'observer' cannot modify proposals.");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const res = await modifyProposal(proposal.proposalId, ir, proposal.version);
      setProposal((prev) => ({
        ...prev,
        status: res?.status || "proposed",
        version: res?.version || prev.version + 1,
        approvalToken: undefined,
      }));
      setSuccessMessage("Modifications saved as new proposal version!");
      setTimeout(() => setSuccessMessage(null), 3000);
    } catch (err: any) {
      setError(err?.message || "Failed to save modifications");
    } finally {
      setSaving(false);
    }
  };

  // Approve proposal
  const handleApprove = async () => {
    if (isObserver) {
      setError("Role 'observer' cannot approve proposals.");
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const res = await approveProposal(proposal.proposalId, proposal.version);
      setProposal((prev) => ({
        ...prev,
        status: "approved",
        approvalToken: res.approvalToken,
        version: res.version,
      }));
      setSuccessMessage("Proposal approved! Click 'Execute / Apply' to build it.");
    } catch (err: any) {
      setError(err?.message || "Failed to approve proposal");
    } finally {
      setLoading(false);
    }
  };

  // Reject proposal
  const handleReject = async () => {
    if (isObserver) {
      setError("Role 'observer' cannot manage proposals.");
      return;
    }
    setLoading(true);
    setError(null);
    try {
      await rejectProposal(proposal.proposalId, proposal.version);
      setProposal((prev) => ({
        ...prev,
        status: "rejected",
      }));
    } catch (err: any) {
      // If the backend prevents proposers from rejecting on server (separation of duties rule),
      // allow the user to dismiss the card locally
      if (err?.message?.includes("proposer cannot reject") || err?.status === 403) {
        setDismissed(true);
      } else {
        setError(err?.message || "Failed to reject proposal");
      }
    } finally {
      setLoading(false);
    }
  };

  // Execute and apply to Grafana
  const handleExecute = async () => {
    if (isObserver) {
      setError("Role 'observer' cannot execute proposals.");
      return;
    }
    if (!proposal.approvalToken) {
      setError("Proposal must be approved first.");
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const res = await executeProposal(
        proposal.proposalId,
        proposal.version,
        proposal.approvalToken
      );
      const isSuccess =
        res.status === "success" ||
        res.status === "executed" ||
        (res as any)?.grafanaResult?.status === "success" ||
        (res as any)?.proposal?.status === "built";

      if (isSuccess) {
        setProposal((prev) => ({ ...prev, status: "executed" }));
        const rawUrl =
          (res as any)?.dashboardUrl ||
          (res as any)?.url ||
          (res as any)?.grafanaResult?.url;
        const fullUrl = rawUrl
          ? rawUrl.startsWith("http")
            ? rawUrl
            : `http://localhost:3000${rawUrl}`
          : null;
        setDashboardUrl(fullUrl);
        if (isDeleteDashboard) {
          if (isFolder) {
            setSuccessMessage(
              `Folder "${ir.name || ir.folderUid}" successfully deleted from Grafana!`
            );
          } else {
            setSuccessMessage(
              `Dashboard "${ir.name}" successfully deleted from Grafana!`
            );
          }
        } else {
          setSuccessMessage(
            `Dashboard "${ir.name}" successfully created in Grafana!`
          );
        }
      } else {
        setError(res.error || "Execution failed. Check Grafana MCP connection.");
      }
    } catch (err: any) {
      setError(err?.message || "Failed to apply dashboard to Grafana");
    } finally {
      setLoading(false);
    }
  };

  const proposerRole = ((proposal as any)?.proposer_role || "").toLowerCase();
  const isMaintainer = currentRole === "maintainer" || proposerRole === "maintainer";
  const requiresAdminEscalation =
    Boolean((proposal as any)?.requires_second_approver) ||
    (proposal as any)?.impact_class === "destructive_delete" ||
    isMaintainer;

  const isDeleteDashboard = Boolean(
    ir?.removeDashboard ||
    (ir?.operation === "remove" && ir?.removeDashboard) ||
    ir?.removeFolder ||
    ir?.operation === "delete" ||
    proposal.operation === "delete" ||
    (proposal as any)?.impact_class === "destructive_delete" ||
    (proposal as any)?.requires_second_approver
  );
  const isFolder = Boolean(
    ir?.removeFolder ||
    ir?.resourceType === "folder" ||
    (proposal as any)?.target_resource?.resourceType === "folder"
  );

  if (proposal.status === "rejected") {
    if (dismissed) return null;
    return (
      <section
        className="proposal-card proposal-card-rejected"
        data-proposal={proposal.proposalId}
      >
        <div className="proposal-rejected-bar">
          <span className="proposal-rejected-icon">✕</span>
          <span className="proposal-rejected-text">
            {isDeleteDashboard ? "Deletion request for" : "Suggestion for"}{" "}
            <strong>{ir.name || (isFolder ? `Folder ${ir.folderUid}` : "Dashboard")}</strong> rejected
          </span>
          <span className="badge" style={{ marginLeft: "auto", fontSize: "11px" }}>
            {isDeleteDashboard ? "Cancelled" : "Rejected"}
          </span>
          <button
            type="button"
            className="proposal-rejected-close"
            onClick={() => setDismissed(true)}
            title="Dismiss"
          >
            ✕
          </button>
        </div>
      </section>
    );
  }

  if (isDeleteDashboard) {
    if (dismissed) return null;

    return (
      <section
        className="proposal-card proposal-card-delete"
        data-proposal={proposal.proposalId}
      >
        {/* Delete Header */}
        <div className="proposal-delete-header">
          <div className="proposal-delete-badge-row">
            <span className="badge badge-red">{isFolder ? "Delete Folder" : "Delete Dashboard"}</span>
            <span
              className={`badge ${
                proposal.status === "executed"
                  ? "badge-green"
                  : proposal.status === "rejected"
                  ? ""
                  : proposal.status === "approved"
                  ? "badge-green"
                  : requiresAdminEscalation
                  ? "badge-amber"
                  : "badge-amber"
              }`}
              style={{ marginLeft: "auto" }}
            >
              {proposal.status === "executed"
                ? "Deleted"
                : proposal.status === "rejected"
                ? "Cancelled / Rejected"
                : proposal.status === "approved"
                ? "Approved"
                : requiresAdminEscalation
                ? "Escalated to Administrator"
                : "Pending Confirmation"} · v{proposal.version}
            </span>
          </div>

          <h3 className="proposal-delete-title">{ir.name || (isFolder ? `Folder ${ir.folderUid}` : "Dashboard")}</h3>
          {ir.dashboardUid && (
            <p className="proposal-delete-uid">
              Dashboard UID: <code>{ir.dashboardUid}</code>
            </p>
          )}
          {ir.folderUid && (
            <p className="proposal-delete-uid">
              Folder UID: <code>{ir.folderUid}</code>
            </p>
          )}
        </div>

        {/* Warning Body */}
        {proposal.status !== "executed" && proposal.status !== "rejected" && (
          <div className="proposal-delete-warning">
            <div className="proposal-delete-warning-icon">⚠️</div>
            <div>
              <strong>Permanent Action</strong>
              <p>
                {isFolder ? (
                  <>
                    This will permanently delete the folder <strong>{ir.name || ir.folderUid}</strong> and all dashboards inside it from your Grafana instance. This cannot be undone.
                  </>
                ) : (
                  <>
                    This will permanently delete the dashboard <strong>{ir.name}</strong>
                    {panels.length > 0 ? ` and its ${panels.length} panel${panels.length > 1 ? "s" : ""}` : ""} from your Grafana instance. This cannot be undone.
                  </>
                )}
              </p>
              {!isFolder && panels.length > 0 && (
                <div className="proposal-delete-panels-list">
                  <span className="proposal-delete-panels-label">Panels to be removed:</span>
                  <div className="proposal-delete-pills">
                    {panels.map((p, idx) => (
                      <span key={p.id || idx} className="proposal-delete-pill">
                        {p.title}
                      </span>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>
        )}

        {/* Feedback Messages */}
        {isObserver && (
          <div style={{ padding: "8px 12px", background: "rgba(234, 179, 8, 0.1)", border: "1px solid rgba(234, 179, 8, 0.3)", borderRadius: "6px", color: "#eab308", fontSize: "12px", marginBottom: "8px" }}>
            🔒 <strong>Read-Only Access:</strong> Your role is <strong>Observer</strong>. Observers cannot approve or execute dashboard deletions.
          </div>
        )}
        {error && <div className="alert error">{error}</div>}
        {successMessage && (
          <div className="alert success">{successMessage}</div>
        )}
        {proposal.status === "rejected" && (
          <div className="alert muted" style={{ background: "rgba(255,255,255,0.04)", border: "1px solid var(--border)", color: "var(--text-muted)" }}>
            Deletion request cancelled or rejected.
          </div>
        )}

        {/* Action Buttons */}
        <div className="proposal-actions">
          {proposal.status === "proposed" && (
            <>
              {requiresAdminEscalation && (
                <div style={{ width: "100%", padding: "10px 14px", background: "rgba(245, 158, 11, 0.12)", border: "1px solid rgba(245, 158, 11, 0.4)", borderRadius: "6px", color: "#f59e0b", fontSize: "12px", marginBottom: "8px" }}>
                  ⏳ <strong>Escalated to Administrator:</strong> Destructive deletions require administrative review and cannot be approved directly in chat. This request is queued under <strong>Admin Console → Pending Deletions</strong>.
                </div>
              )}

              {/* If viewer is an administrator, offer direct link to Pending Deletions tab in Admin Console */}
              {currentRole === "admin" && (
                <button
                  type="button"
                  className="btn primary"
                  onClick={() => {
                    window.dispatchEvent(new CustomEvent("grafana-ai:open-admin-pending-deletions"));
                  }}
                  style={{
                    background: "#ef4444",
                    color: "#ffffff",
                    borderColor: "#dc2626",
                    fontWeight: 600,
                  }}
                >
                  Review in Pending Deletions Console ↗
                </button>
              )}

              <button
                type="button"
                className="btn quiet"
                disabled={loading}
                title="Dismiss from chat view"
                onClick={() => setDismissed(true)}
              >
                Dismiss
              </button>
            </>
          )}

          {proposal.status === "approved" && (
            <>
              <button
                type="button"
                className="btn danger"
                disabled={loading || isObserver}
                title={isObserver ? "Observers cannot execute deletions" : undefined}
                onClick={handleExecute}
                style={{
                  background: "#ef4444",
                  color: "#ffffff",
                  borderColor: "#dc2626",
                  fontWeight: 700,
                  opacity: isObserver ? 0.45 : 1,
                }}
              >
                {loading ? "Deleting from Grafana…" : "Confirm & Delete from Grafana"}
              </button>
              <button
                type="button"
                className="btn quiet"
                disabled={loading}
                onClick={() => setDismissed(true)}
              >
                Dismiss
              </button>
            </>
          )}

          {proposal.status === "executed" && (
            <button
              type="button"
              className="btn quiet"
              onClick={() => setDismissed(true)}
            >
              Dismiss
            </button>
          )}
        </div>
      </section>
    );
  }

  return (
    <section
      className="proposal-card"
      data-proposal={proposal.proposalId}
    >
      {/* Top Header Bar */}
      <div className="proposal-top">
        <input
          className="proposal-name-input"
          type="text"
          value={ir.name}
          onChange={(e) => handleNameChange(e.target.value)}
          title="Edit Dashboard Name"
        />

        <label style={{ display: "grid", gap: "2px", color: "var(--muted)", fontSize: "0.72rem", fontWeight: 600 }}>
          Time range
          <select
            value={currentTimeRange}
            onChange={(e) => handleTimeRangeChange(e.target.value)}
            style={{ padding: "5px 8px", borderRadius: "var(--radius-sm)", border: "1px solid var(--border)", background: "var(--bg)", color: "var(--text)" }}
          >
            {TIME_RANGES.map((v) => (
              <option key={v} value={v}>
                {v}
              </option>
            ))}
          </select>
        </label>

        {availableTargets.length > 0 && (
          <label style={{ display: "grid", gap: "2px", color: "var(--muted)", fontSize: "0.72rem", fontWeight: 600 }}>
            Target
            <select
              value={currentTarget}
              onChange={(e) => handleTargetChange(e.target.value)}
              style={{ padding: "5px 8px", borderRadius: "var(--radius-sm)", border: "1px solid var(--border)", background: "var(--bg)", color: "var(--text)" }}
            >
              {availableTargets.map((v) => (
                <option key={v} value={v}>
                  {v}
                </option>
              ))}
            </select>
          </label>
        )}

        <span
          className={`badge ${
            proposal.status === "executed"
              ? "badge-green"
              : proposal.status === "rejected"
              ? ""
              : "badge-violet"
          }`}
          style={{ marginLeft: "auto" }}
        >
          {proposal.status} · v{proposal.version}
        </span>
      </div>

      {/* Multiple Options Chooser */}
      {panels.length > 1 && (
        <div className="proposal-filter-bar">
          <span style={{ fontWeight: 600, color: "var(--text)" }}>Quick Filter:</span>
          <span style={{ color: "var(--muted)" }}>
            Select one to focus, or keep all:
          </span>
          {panels.map((p, i) => (
            <button
              key={p.id || i}
              type="button"
              className="btn quiet"
              style={{ fontSize: "11px", padding: "2px 8px", color: "var(--primary)" }}
              onClick={() => handleKeepOnlyPanel(i)}
              title={`Keep only ${p.title} panel`}
            >
              Only {p.title}
            </button>
          ))}
        </div>
      )}

      {/* Panels Grid */}
      <div className="proposal-grid">
        {panels.map((panel, idx) => {
          const viz = (panel.visualizationType || "gauge").toLowerCase();
          return (
            <article key={panel.id || idx} className="proposal-panel">
              {/* Panel Header */}
              <div style={{ display: "flex", gap: "8px", alignItems: "center", flexWrap: "wrap" }}>
                <input
                  type="text"
                  value={panel.title}
                  onChange={(e) => handlePanelTitleChange(idx, e.target.value)}
                  style={{ flex: 1, fontWeight: 700, fontSize: "0.9rem", padding: "5px 8px", background: "var(--bg-soft)", border: "1px solid var(--border)", borderRadius: "var(--radius-sm)", color: "var(--text)" }}
                  title="Edit Panel Title"
                />

                <button
                  type="button"
                  className="btn quiet"
                  style={{ color: "var(--danger)", fontSize: "11px", padding: "4px 8px" }}
                  onClick={() => handleRemovePanel(idx)}
                >
                  Remove
                </button>

                <label style={{ display: "grid", gap: "2px", color: "var(--muted)", fontSize: "0.72rem", fontWeight: 600 }}>
                  Viz
                  <select
                    value={viz}
                    onChange={(e) =>
                      handleVisualizationChange(idx, e.target.value)
                    }
                    style={{ padding: "4px 8px", borderRadius: "var(--radius-sm)", border: "1px solid var(--border)", background: "var(--bg-soft)", color: "var(--text)", fontSize: "0.8rem" }}
                  >
                    {VIZ_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </label>
              </div>

              {/* Graphical Preview Box */}
              <div className="proposal-preview">
                <RenderExactPreview panel={panel} />
              </div>

              {/* Metric and Target info footer */}
              <div style={{ display: "grid", gap: "4px", color: "var(--muted)", fontSize: "0.78rem" }}>
                {panel.metric && (
                  <div>
                    <span style={{ color: "var(--muted)" }}>Metric</span>
                    <b style={{ color: "var(--text)", display: "block", marginTop: "2px" }}>
                      {panel.metric}
                    </b>
                  </div>
                )}
                {panel.query && (
                  <details>
                    <summary style={{ cursor: "pointer", color: "var(--primary)", fontWeight: 600 }}>Query</summary>
                    <code style={{ display: "block", whiteSpace: "pre-wrap", color: "var(--code)", padding: "6px 8px", background: "var(--bg-soft)", border: "1px solid var(--border)", borderRadius: "var(--radius-sm)", marginTop: "4px", overflowWrap: "anywhere" }}>
                      {panel.query}
                    </code>
                  </details>
                )}
              </div>
            </article>
          );
        })}
      </div>

      {/* Feedback Messages */}
      {error && (
        <div style={{ color: "var(--danger)", background: "var(--danger-soft)", border: "1px solid rgba(240, 113, 120, 0.3)", padding: "8px 12px", borderRadius: "var(--radius-sm)", fontSize: "0.84rem" }}>
          ⚠️ {error}
        </div>
      )}

      {successMessage && (
        <div style={{ color: "var(--green)", background: "var(--green-soft)", border: "1px solid rgba(62, 207, 142, 0.3)", padding: "8px 12px", borderRadius: "var(--radius-sm)", fontSize: "0.84rem", display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <span>✅ {successMessage}</span>
          {dashboardUrl && (
            <a
              href={dashboardUrl}
              target="_blank"
              rel="noreferrer"
              style={{
                color: "var(--green)",
                fontWeight: 700,
                textDecoration: "underline",
              }}
            >
              Open dashboard ↗
            </a>
          )}
        </div>
      )}

      {isObserver && (
        <div style={{ padding: "8px 12px", background: "rgba(234, 179, 8, 0.1)", border: "1px solid rgba(234, 179, 8, 0.3)", borderRadius: "6px", color: "#eab308", fontSize: "12px", marginBottom: "8px" }}>
          🔒 <strong>Read-Only Access:</strong> Your role is <strong>Observer</strong>. Observers cannot approve, modify, or execute dashboard proposals.
        </div>
      )}

      {/* Action Buttons */}
      <div className="proposal-actions">
        <button
          type="button"
          className="btn"
          disabled={saving || loading || isObserver || proposal.status === "executed"}
          title={isObserver ? "Observers cannot modify proposals" : undefined}
          onClick={handleSaveModifications}
        >
          {saving ? "Saving…" : "Save modifications"}
        </button>

        <button
          type="button"
          className="btn"
          disabled={loading || isObserver || proposal.status !== "proposed"}
          title={isObserver ? "Observers cannot approve proposals" : undefined}
          onClick={handleApprove}
          style={{
            background: "var(--green-soft)",
            color: "var(--green)",
            borderColor: "rgba(62, 207, 142, 0.35)",
            opacity: (proposal.status !== "proposed" || isObserver) ? 0.45 : 1,
          }}
        >
          {loading ? "Approving…" : "Approve"}
        </button>

        <button
          type="button"
          className="btn primary"
          disabled={loading || isObserver || proposal.status !== "approved"}
          title={isObserver ? "Observers cannot execute proposals" : undefined}
          onClick={handleExecute}
          style={{
            opacity: (proposal.status !== "approved" || isObserver) ? 0.45 : 1,
          }}
        >
          {loading ? "Executing…" : "Execute / Apply"}
        </button>

        {proposal.status !== "executed" && (
          <button
            type="button"
            className="btn quiet"
            disabled={loading || isObserver}
            title={isObserver ? "Observers cannot reject proposals" : undefined}
            onClick={handleReject}
          >
            Reject
          </button>
        )}

        {proposal.status === "executed" && dashboardUrl && (
          <a
            href={dashboardUrl}
            target="_blank"
            rel="noreferrer"
            className="btn quiet"
            style={{ color: "var(--green)", background: "var(--green-soft)", border: "1px solid rgba(62, 207, 142, 0.4)" }}
          >
            Open dashboard ↗
          </a>
        )}
      </div>
    </section>
  );
}

function getPanelSeries(panel: PanelIR) {
  const qr = (panel as any).queryResult;
  return ((qr?.series || []) as Array<{ labels?: Record<string, string>; points?: Array<{ timestamp: number | string; value: number | null }> }>)
    .map((s, index) => ({
      index,
      labels: s.labels || {},
      points: (s.points || [])
        .map((p) => ({ timestamp: Number(p.timestamp), value: Number(p.value) }))
        .filter((p) => Number.isFinite(p.timestamp) && Number.isFinite(p.value)),
    }))
    .filter((s) => s.points.length > 0);
}

function getLatestPoint(panel: PanelIR) {
  const s = getPanelSeries(panel);
  return s.flatMap((item) => item.points).sort((a, b) => b.timestamp - a.timestamp)[0] || null;
}

function formatPanelValue(v: number | null | undefined, panel: PanelIR) {
  if (v == null || !Number.isFinite(Number(v))) return "—";
  const unit = panel.visualizationConfig?.unit;
  const suffix = unit === "percent" || unit === "%" ? "%" : unit === "celsius" ? " °C" : unit === "bytes" ? " B" : unit ? ` ${unit}` : "";
  return `${Number(v).toLocaleString(undefined, { maximumFractionDigits: 2 })}${suffix}`;
}

/**
 * Renders SVG visualization themed with the Grafana application palette
 */
function RenderExactPreview({ panel }: { panel: PanelIR }) {
  const viz = (panel.visualizationType || "timeseries").toLowerCase();
  const cfg = (panel as any).visualizationConfig || {};
  const queryResult = (panel as any).queryResult;

  if (queryResult?.status === "loading") {
    return <div className="empty" style={{ textAlign: "center", color: "var(--muted)", padding: "40px" }}>Loading preview...</div>;
  }
  if (queryResult?.status === "error") {
    return <div className="empty error" style={{ textAlign: "center", color: "#f87171", padding: "40px" }}>{queryResult.error || "Datasource query failed"}</div>;
  }

  // 1. Radial SVG Gauge
  if (viz === "gauge") {
    const latestPt = getLatestPoint(panel);
    let rawVal = latestPt?.value ?? (typeof queryResult?.value === "number" ? queryResult.value : 0);
    const min = typeof cfg.min === "number" ? cfg.min : 0;
    const max = typeof cfg.max === "number" ? cfg.max : 100;
    const ratio = Math.max(0, Math.min(1, (rawVal - min) / (max - min || 1)));
    const angle = -90 + ratio * 180;
    const rad = (angle * Math.PI) / 180;
    const x = 150 + 105 * Math.cos(rad);
    const y = 135 + 105 * Math.sin(rad);
    const display = formatPanelValue(rawVal, panel);

    return (
      <svg className="gauge" viewBox="0 0 300 175" style={{ width: "100%", height: "100%" }}>
        <text x="150" y="42" textAnchor="middle" fill="var(--muted)" fontSize="13" fontWeight="600">
          {panel.title}
        </text>
        <path d="M45 135 A105 105 0 0 1 255 135" fill="none" stroke="var(--border-strong)" strokeWidth="18" strokeLinecap="round" />
        <path d="M45 135 A105 105 0 0 1 255 135" fill="none" stroke="var(--primary)" strokeWidth="18" strokeLinecap="round" pathLength="100" strokeDasharray={`${ratio * 100} 100`} />
        <line x1="150" y1="135" x2={x} y2={y} stroke="var(--text)" strokeWidth="3" strokeLinecap="round" />
        <circle cx="150" cy="135" r="4" fill="var(--primary)" />
        <text x="150" y="165" textAnchor="middle" fill="var(--text)" fontSize="22" fontWeight="bold">{display}</text>
      </svg>
    );
  }

  // 2. Real Time Series SVG Chart from actual Prometheus points
  if (viz === "timeseries") {
    const data = getPanelSeries(panel);
    if (!data.length) {
      return <div className="empty" style={{ textAlign: "center", color: "var(--muted)", padding: "40px" }}>No data available</div>;
    }
    const all = data.flatMap((s) => s.points);
    const xs = all.map((p) => p.timestamp);
    const ys = all.map((p) => p.value);
    const xmin = Math.min(...xs);
    const xmax = Math.max(...xs);
    const ymin = Math.min(...ys);
    const ymax = Math.max(...ys);
    const xd = xmax - xmin || 1;
    const yd = ymax - ymin || 1;
    const xy = (p: { timestamp: number; value: number }) => ({
      x: 34 + ((p.timestamp - xmin) / xd) * 532,
      y: 178 - ((p.value - ymin) / yd) * 140,
    });
    const colors = ["#55d7c3", "#f5b95f", "#8aa8ff", "#ef769f"];
    const latestPt = getLatestPoint(panel);

    return (
      <svg className="chart" viewBox="0 0 600 210" style={{ width: "100%", height: "100%" }}>
        <line x1="34" y1="178" x2="566" y2="178" stroke="var(--border)" />
        <line x1="34" y1="38" x2="34" y2="178" stroke="var(--border)" />
        <line x1="34" y1="108" x2="566" y2="108" stroke="var(--border)" strokeDasharray="4" opacity="0.3" />

        {data.map((s, i) => {
          const color = colors[i % colors.length];
          const dPath = s.points
            .map((p, j) => {
              const c = xy(p);
              return `${j ? "L" : "M"} ${c.x} ${c.y}`;
            })
            .join(" ");
          return (
            <g key={i}>
              <path d={dPath} fill="none" stroke={color} strokeWidth="2.5" />
              {s.points.map((p, j) => {
                const c = xy(p);
                return (
                  <circle
                    key={j}
                    cx={c.x}
                    cy={c.y}
                    r={3.5}
                    fill={color}
                  >
                    <title>{`${new Date(p.timestamp * 1000).toLocaleTimeString()}: ${p.value}`}</title>
                  </circle>
                );
              })}
            </g>
          );
        })}

        <text x="38" y="25" fill="#55d7c3" fontSize="13" fontWeight="bold">
          {latestPt ? `Latest ${formatPanelValue(latestPt.value, panel)}` : panel.title}
        </text>
      </svg>
    );
  }

  // 3. Real Stat KPI
  if (viz === "stat") {
    const latestPt = getLatestPoint(panel);
    return (
      <div className="stat" style={{ textAlign: "center", display: "grid", gap: "4px", padding: "20px" }}>
        <strong style={{ fontSize: "3.2rem", color: "var(--primary)" }}>
          {latestPt ? formatPanelValue(latestPt.value, panel) : "—"}
        </strong>
        <span style={{ color: "var(--muted)", fontSize: "0.9rem" }}>
          Current live result
        </span>
      </div>
    );
  }

  // 4. Real Table / Logs
  const data = getPanelSeries(panel);
  if (data.length > 0) {
    return (
      <div className="table" style={{ width: "100%", height: "100%", overflow: "auto", padding: "10px" }}>
        <table style={{ width: "100%", borderCollapse: "collapse", fontSize: "0.78rem", color: "var(--text)" }}>
          <thead>
            <tr style={{ borderBottom: "1px solid var(--border)", color: "var(--muted)" }}>
              <th style={{ padding: "6px", textAlign: "left" }}>Labels</th>
              <th style={{ padding: "6px", textAlign: "left" }}>Timestamp</th>
              <th style={{ padding: "6px", textAlign: "left" }}>Value</th>
            </tr>
          </thead>
          <tbody>
            {data.map((s) =>
              s.points.slice(-6).map((p, j) => (
                <tr key={`${s.index}-${j}`} style={{ borderBottom: "1px solid var(--border)" }}>
                  <td style={{ padding: "6px" }}>{Object.entries(s.labels).map(([k, v]) => `${k}=${v}`).join(", ") || "—"}</td>
                  <td style={{ padding: "6px" }}>{new Date(p.timestamp * 1000).toLocaleTimeString()}</td>
                  <td style={{ padding: "6px", color: "var(--primary)" }}>{formatPanelValue(p.value, panel)}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    );
  }

  return (
    <div className="empty" style={{ textAlign: "center", color: "var(--muted)", padding: "40px" }}>
      No data available
    </div>
  );
}
