import { Tabs } from "radix-ui";
import type { ReactNode } from "react";
import { fmtCount } from "../../lib/format";
import type { PipelineStage } from "../../views/pipelineParams";

export function PipelineFunnelTabs({
  stage,
  onStageChange,
  pendingSeeds,
  eligiblePending,
  localUpgradePending,
  addStage,
  fetchStage,
  indexStage,
}: {
  stage: PipelineStage;
  onStageChange: (next: PipelineStage) => void;
  pendingSeeds: number;
  eligiblePending: number;
  localUpgradePending: number;
  addStage: ReactNode;
  fetchStage: ReactNode;
  indexStage: ReactNode;
}) {
  const handleTriggerClick = (el: HTMLButtonElement) => {
    el.scrollIntoView?.({ block: "nearest", inline: "nearest" });
  };

  return (
    <Tabs.Root
      value={stage}
      onValueChange={(value) => onStageChange(value as PipelineStage)}
      className="flex flex-col gap-4"
    >
      <div className="panel overflow-hidden">
        <Tabs.List
          aria-label="Pipeline stages"
          className="no-scrollbar flex overflow-x-auto scroll-px-2 border-b border-line sm:grid sm:grid-cols-3 sm:overflow-visible"
        >
          <Tabs.Trigger
            value="add"
            onClick={(e) => handleTriggerClick(e.currentTarget)}
            className="tab flex-none min-h-14 flex-col !items-start !justify-center gap-0.5 whitespace-nowrap !px-4 !py-2.5 text-left sm:min-w-0 sm:border-r sm:border-line"
          >
            <span className="font-mono text-[11px] font-semibold tracking-[0.12em]">
              1. ADD MUSIC
            </span>
            <span className="font-sans text-[11px] font-normal tracking-normal normal-case text-ink-faint">
              Local folder · Artists
            </span>
          </Tabs.Trigger>

          <Tabs.Trigger
            value="fetch"
            onClick={(e) => handleTriggerClick(e.currentTarget)}
            className="tab flex-none min-h-14 flex-col !items-start !justify-center gap-0.5 whitespace-nowrap !px-4 !py-2.5 text-left sm:min-w-0 sm:border-r sm:border-line"
          >
            <span className="font-mono text-[11px] font-semibold tracking-[0.12em]">
              2. FETCH TRACKS
            </span>
            <span className="flex items-center gap-1.5 font-sans text-[11px] font-normal tracking-normal normal-case text-ink-faint">
              <span className="font-num">{fmtCount(pendingSeeds)} pending</span>
            </span>
          </Tabs.Trigger>

          <Tabs.Trigger
            value="index"
            onClick={(e) => handleTriggerClick(e.currentTarget)}
            className="tab flex-none min-h-14 flex-col !items-start !justify-center gap-0.5 whitespace-nowrap !px-4 !py-2.5 text-left sm:min-w-0"
          >
            <span className="font-mono text-[11px] font-semibold tracking-[0.12em]">
              3. INDEX AUDIO
            </span>
            <span className="flex flex-wrap items-center gap-1.5 font-sans text-[11px] font-normal tracking-normal normal-case text-ink-faint">
              <span className="font-num">{fmtCount(eligiblePending)} pending</span>
              {localUpgradePending > 0 ? (
                <span className="pill font-num !px-1.5 !py-0 !text-[9px] pill-active">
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
