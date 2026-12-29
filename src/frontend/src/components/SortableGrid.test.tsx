import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { SortableGrid } from './SortableGrid'

describe('SortableGrid', () => {
  it.each(['Enter', 'Space'])('leaves %s on a button inside a card to the button', (code) => {
    // A prevented keydown never becomes a click, so the start/stop buttons would
    // be unusable by keyboard.
    render(
      <SortableGrid
        items={[{ id: 'a' }]}
        onReorder={vi.fn()}
        renderItem={() => <button type="button">start</button>}
      />,
    )
    const notCancelled = fireEvent.keyDown(screen.getByText('start'), { code })
    expect(notCancelled).toBe(true)
  })

  it('still starts a keyboard drag from the card itself', () => {
    const { container } = render(
      <SortableGrid items={[{ id: 'a' }]} onReorder={vi.fn()} renderItem={() => <span>card</span>} />,
    )
    const card = container.querySelector('[aria-roledescription="sortable"]')!
    expect(fireEvent.keyDown(card, { code: 'Space' })).toBe(false)
  })
})
