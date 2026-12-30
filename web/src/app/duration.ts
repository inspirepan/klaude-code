import { useCallback, useState } from 'react'

const DURATION_KEY = 'dsh.trajectory.duration'

function readActualDuration(): boolean {
  try {
    return window.localStorage.getItem(DURATION_KEY) === 'true'
  } catch {
    return false
  }
}

export function useActualDuration(): readonly [boolean, (next: boolean) => void] {
  const [actualDuration, setValue] = useState(readActualDuration)
  const setActualDuration = useCallback((next: boolean) => {
    setValue(next)
    try {
      window.localStorage.setItem(DURATION_KEY, String(next))
    } catch {
    }
  }, [])
  return [actualDuration, setActualDuration]
}
