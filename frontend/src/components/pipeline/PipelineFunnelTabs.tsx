import { Tabs } from "radix-ui";
import { useEffect, useRef, type ReactNode } from "react";
import { fmtCount } from "../../lib/format";
import type { PipelineStage } from "../../views/pipelineParams";

export function PipelineFunnelTabs({
  stage,
  onStageChange,
  trustedPending,
  untrustedPending,
  eligiblePending,
  localUpgradePending,
  muqPendingCount = 0,
  addStage,
  fetchStage,
  indexStage,
}: {
  stage: PipelineStage;
  onStageChange: (next: PipelineStage) => void;
  trustedPending: number;
  untrustedPending: number;
  eligiblePending: number;
  localUpgradePending: number;
  muqPendingCount?: number;
  addStage: ReactNode;
  fetchStage: ReactNode;
  indexStage: ReactNode;
}) {
  const listRef = useRef<HTMLDivElement | null>(null);
  const triggerRefs = useRef<Record<PipelineStage, HTMLButtonElement | null>>({
    add: null,
    fetch: null,
    index: null,
  });

  const ensureTriggerVisible = (triggerEl: HTMLButtonElement | null) => {
    const listEl = listRef.current;
    if (!listEl || !triggerEl || listEl.clientWidth <= 0) return;
    const triggerLeft = triggerEl.offsetLeft;
    const triggerRight = triggerLeft + triggerEl.offsetWidth;
    const viewLeft = listEl.scrollLeft;
    const viewRight = viewLeft + listEl.clientWidth;
    if (triggerRight > viewRight) {
      listEl.scrollLeft = triggerRight - listEl.clientWidth;
    } else if (triggerLeft < viewLeft) {
      listEl.scrollLeft = triggerLeft;
    }
  };

  useEffect(() => {
    ensureTriggerVisible(triggerRefs.current[stage]);
  }, [stage]);

  return (
    <Tabs.Root
      value={stage}
      onValueChange={(value) => onStageChange(value as PipelineStage)}
      className="flex flex-col gap-4"
    >
      <div className="panel overflow-hidden">
        <Tabs.List
          ref={listRef}
          aria-label="Pipeline stages"
          className="relative grid grid-cols-3 border-b border-line"
        >
          <Tabs.Trigger
            ref={(el) => {
              triggerRefs.current.add = el;
            }}
            value="add"
            onClick={(e) => ensureTriggerVisible(e.currentTarget)}
            className="tab min-h-14 min-w-0 flex-col !items-start !justify-center gap-0.5 border-r border-line !px-2 !py-2.5 text-left sm:!px-4"
          >
            <span className="font-mono text-[10px] font-semibold leading-tight tracking-[0.05em] sm:whitespace-nowrap sm:text-[11px] sm:tracking-[0.12em]">
              1. ADD MUSIC
            </span>
            <span className="font-sans text-[11px] font-normal leading-tight tracking-normal normal-case text-ink-faint">
              Local folder · Artists
            </span>
          </Tabs.Trigger>

          <Tabs.Trigger
            ref={(el) => {
              triggerRefs.current.fetch = el;
            }}
            value="fetch"
            onClick={(e) => ensureTriggerVisible(e.currentTarget)}
            className="tab min-h-14 min-w-0 flex-col !items-start !justify-center gap-0.5 border-r border-line !px-2 !py-2.5 text-left sm:!px-4"
          >
            <span className="font-mono text-[10px] font-semibold leading-tight tracking-[0.05em] sm:whitespace-nowrap sm:text-[11px] sm:tracking-[0.12em]">
              2. FETCH TRACKS
            </span>
            <span className="flex flex-wrap items-center gap-1.5 font-sans text-[11px] font-normal leading-tight tracking-normal normal-case text-ink-faint">
              <span className="font-num">{fmtCount(trustedPending)} ready</span>
              {untrustedPending > 0 && trustedPending === 0 ? (
                <span className="font-num text-ink-faint/80">
                  · {fmtCount(untrustedPending)} snowball
                </span>
              ) : null}
            </span>
          </Tabs.Trigger>

          <Tabs.Trigger
            ref={(el) => {
              triggerRefs.current.index = el;
            }}
            value="index"
            onClick={(e) => ensureTriggerVisible(e.currentTarget)}
            className="tab min-h-14 min-w-0 flex-col !items-start !justify-center gap-0.5 !px-2 !py-2.5 text-left sm:!px-4"
          >
            <span className="font-mono text-[10px] font-semibold leading-tight tracking-[0.05em] sm:whitespace-nowrap sm:text-[11px] sm:tracking-[0.12em]">
              3. INDEX AUDIO
            </span>
            <span className="flex flex-wrap items-center gap-1.5 font-sans text-[11px] font-normal leading-tight tracking-normal normal-case text-ink-faint">
              <span className="font-num">{fmtCount(eligiblePending)} pending</span>
              {eligiblePending === 0 && muqPendingCount > 0 ? (
                <span className="pill font-num whitespace-nowrap !px-1 !py-0 !text-[9px] pill-active sm:!px-1.5">
                  {fmtCount(muqPendingCount)} MuQ pending
                </span>
              ) : null}
              {localUpgradePending > 0 ? (
                <span className="pill font-num whitespace-nowrap !px-1 !py-0 !text-[9px] pill-active sm:!px-1.5">
                  {fmtCount(localUpgradePending)} local HD
                </span>
              ) : null}
            </span>
          </Tabs.Trigger>
        </Tabs.List>
      </div>

      <Tabs.Content value="add" className="focus-visible:outline-none">
        {addStage}
      </Tabs.Content>
      <Tabs.Content value="fetch" className="focus-visible:outline-none">
        {fetchStage}
      </Tabs.Content>
      <Tabs.Content value="index" className="focus-visible:outline-none">
        {indexStage}
      </Tabs.Content>
    </Tabs.Root>
  );
}
