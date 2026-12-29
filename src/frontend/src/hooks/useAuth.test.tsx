import { renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useAuth } from './useAuth'

describe('useAuth', () => {
  beforeEach(() => localStorage.setItem('naiad_token', 'tok'))
  afterEach(() => {
    vi.unstubAllGlobals()
    localStorage.clear()
  })

  it('drops the token when the server rejects it', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 401 })))
    const { result } = renderHook(() => useAuth())
    await waitFor(() => expect(result.current.authed).toBe(false))
    expect(localStorage.getItem('naiad_token')).toBeNull()
  })

  it.each([
    ['is unreachable', async () => { throw new TypeError('Failed to fetch') }],
    ['is restarting', async () => new Response('{}', { status: 502 })],
  ])('keeps the token when the server %s', async (_name, impl) => {
    vi.stubGlobal('fetch', vi.fn(impl))
    const { result } = renderHook(() => useAuth())
    await waitFor(() => expect(result.current.authed).toBe(true))
    expect(localStorage.getItem('naiad_token')).toBe('tok')
  })
})
