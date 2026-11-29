import { useEffect, useId, useRef } from 'react'
import type { ReactNode } from 'react'

export function Drawer({ kind, title, closeLabel, close, children }: {
  kind: string
  title: string
  closeLabel: string
  close: () => void
  children: ReactNode
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const heading = useId()
  useEffect(() => {
    dialog.current!.showModal()
  }, [])

  return <dialog
    className="drawer"
    ref={dialog}
    onCancel={close}
    onClick={event => {
      if (event.target !== event.currentTarget) return
      const { left, right, top, bottom } = event.currentTarget.getBoundingClientRect()
      const { clientX, clientY } = event
      if (clientX < left || clientX >= right || clientY < top || clientY >= bottom) close()
    }}
    aria-labelledby={heading}
  >
    <div className="drawer-head">
      <div><div className="eyebrow">{kind}</div><h2 id={heading}>{title}</h2></div>
      <button className="close" aria-label={closeLabel} onClick={close}>×</button>
    </div>
    {children}
  </dialog>
}

export function EvidenceLinks({ ids, open }: { ids: string[]; open: (id: string) => void }) {
  return <div className="evidence-links">
    {ids.map(id => <button className="evidence-link" key={id} onClick={() => open(id)}>{id} ↗</button>)}
  </div>
}
