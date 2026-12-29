import { useCallback, useEffect, useState } from 'react'
import { ApiError, clearToken, login as apiLogin, setToken, verify } from '../api/client'

export function useAuth() {
  const [authed, setAuthed] = useState<boolean | null>(null) // null = checking

  useEffect(() => {
    verify()
      .then(() => setAuthed(true))
      .catch((e: unknown) => {
        // Only a real rejection invalidates the token. When the server is merely
        // unreachable (restart, phone offline in the installed app) keep it and show
        // the app with its load errors; a later 401 still leads to the login screen.
        const rejected = e instanceof ApiError && e.status === 401
        if (rejected) clearToken()
        setAuthed(!rejected)
      })
  }, [])

  // A 401 from any request — or an explicit logout — dispatches this event.
  useEffect(() => {
    const onUnauthorized = () => setAuthed(false)
    window.addEventListener('naiad:unauthorized', onUnauthorized)
    return () => window.removeEventListener('naiad:unauthorized', onUnauthorized)
  }, [])

  const login = useCallback(async (password: string) => {
    const res = await apiLogin(password)
    setToken(res.token)
    setAuthed(true)
  }, [])

  return { authed, login }
}
