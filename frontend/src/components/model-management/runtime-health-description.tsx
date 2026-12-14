import { Tooltip } from "@base-ui/react/tooltip"
import { Fragment, type ReactElement } from "react"

import type { ModelRuntime } from "../../data-sources/apim/types"
import { runtimeHealthDescriptionParts } from "../../lib/runtime-health"

export function RuntimeHealthDescription({ runtime }: { runtime: ModelRuntime }) {
  return <>{runtimeHealthDescriptionParts(runtime).map((part, index) =>
    <Fragment key={`${index}-${part.businessName ? "name" : "copy"}`}>
      {index > 0 && " · "}
      {part.businessName ? <span data-no-localize title={part.text}>{part.text}</span> : <span>{part.text}</span>}
    </Fragment>)}</>
}

export function RuntimeHealthTooltip({ runtime, children }: { runtime: ModelRuntime | undefined; children: ReactElement }) {
  if (!runtime) return children
  return <Tooltip.Provider><Tooltip.Root>
    <Tooltip.Trigger render={children} />
    <Tooltip.Portal><Tooltip.Positioner side="top" sideOffset={6}>
      <Tooltip.Popup className="field-help-popup"><RuntimeHealthDescription runtime={runtime} /></Tooltip.Popup>
    </Tooltip.Positioner></Tooltip.Portal>
  </Tooltip.Root></Tooltip.Provider>
}
