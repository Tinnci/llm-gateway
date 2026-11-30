/** Declarative GenUI card rendering helper for the Voice Harness panel. */
import { html, nothing, type TemplateResult } from "lit";

export interface GenUiAction {
  kind?: "ha_service" | "prompt";
  domain?: string;
  service?: string;
  data?: Record<string, unknown>;
  text?: string;
}

export interface GenUiBlock {
  type: "stat_row" | "checklist" | "keyvalue" | "timeline" | "table" | "callout";
  entity_id?: string;
  text?: string;
  tone?: string;
  items?: Array<Record<string, unknown>>;
  pairs?: Array<{ key?: string; value?: string }>;
  headers?: string[];
  rows?: unknown[][];
}

export interface GenUiCard {
  title: string;
  subtitle?: string;
  ttl_s?: number;
  pin?: boolean;
  blocks: GenUiBlock[];
  actions?: Array<{ label: string; action?: GenUiAction }>;
}

export function renderGenUiCard(
  card: GenUiCard | null | undefined,
  onAction?: (action: GenUiAction) => void
): TemplateResult | typeof nothing {
  if (!card || (!card.title && !card.blocks?.length)) {
    return nothing;
  }
  return html`
    <section class="genui-card" aria-label=${card.title}>
      <header class="genui-card-head">
        <strong>${card.title}</strong>
        ${card.subtitle ? html`<span class="genui-card-sub">${card.subtitle}</span>` : nothing}
      </header>
      <div class="genui-card-blocks">
        ${(card.blocks ?? []).map((blk) => renderBlock(blk, onAction))}
      </div>
      ${card.actions?.length
        ? html`
            <footer class="genui-card-actions">
              ${card.actions.map((act) => {
                const payload = act.action;
                const enabled = Boolean(payload && (payload.service || payload.text));
                return html`
                  <button
                    class="genui-action-btn"
                    ?disabled=${!enabled}
                    @click=${() => enabled && payload && onAction?.(payload)}
                  >
                    ${act.label}
                  </button>
                `;
              })}
            </footer>
          `
        : nothing}
    </section>
  `;
}

function renderBlock(
  blk: GenUiBlock,
  onAction?: (action: GenUiAction) => void
): TemplateResult {
  if (blk.type === "stat_row") {
    return html`
      <div class="genui-stat-row">
        ${(blk.items ?? []).map(
          (item) => html`
            <div class="genui-stat">
              <span class="genui-stat-label">${String(item.label ?? "")}</span>
              <strong class="genui-stat-value">${String(item.value ?? "")}</strong>
            </div>
          `
        )}
      </div>
    `;
  }
  if (blk.type === "checklist") {
    const eid = blk.entity_id ?? "";
    return html`
      <ul class="genui-checklist">
        ${(blk.items ?? []).map((item) => {
          const done = item.status === "completed";
          const uid = String(item.uid ?? item.summary ?? "");
          return html`
            <li>
              <label>
                <input
                  type="checkbox"
                  ?checked=${done}
                  ?disabled=${!eid}
                  @change=${() =>
                    eid &&
                    onAction?.({
                      kind: "ha_service",
                      domain: "todo",
                      service: "update_item",
                      data: { entity_id: eid, item: uid, status: done ? "needs_action" : "completed" },
                    })}
                />
                <span>${String(item.summary ?? "")}</span>
              </label>
            </li>
          `;
        })}
      </ul>
    `;
  }
  if (blk.type === "keyvalue") {
    return html`
      <dl class="genui-kv">
        ${(blk.pairs ?? []).map(
          (pair) => html`<dt>${pair.key ?? ""}</dt><dd>${pair.value ?? ""}</dd>`
        )}
      </dl>
    `;
  }
  if (blk.type === "timeline") {
    return html`
      <ul class="genui-timeline">
        ${(blk.items ?? []).map(
          (item) => html`
            <li>
              <time>${String(item.time ?? "")}</time>
              <strong>${String(item.title ?? "")}</strong>
              ${item.desc ? html`<span>${String(item.desc)}</span>` : nothing}
            </li>
          `
        )}
      </ul>
    `;
  }
  if (blk.type === "table") {
    return html`
      <table class="genui-table">
        <thead>
          <tr>${(blk.headers ?? []).map((h) => html`<th>${h}</th>`)}</tr>
        </thead>
        <tbody>
          ${(blk.rows ?? []).map(
            (row) => html`<tr>${row.map((cell) => html`<td>${String(cell ?? "")}</td>`)}</tr>`
          )}
        </tbody>
      </table>
    `;
  }
  return html`<div class="genui-callout">${blk.text ?? ""}</div>`;
}
