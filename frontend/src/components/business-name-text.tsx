import { useEffect, useState } from "react"

import { translateForLocale, useLocale } from "../locales/index"

export const BUSINESS_NAME_TOKEN = "{businessName}"

export function BusinessNameText({ name, children }: { name: string; children: string }) {
  const { locale } = useLocale()
  const [translation, setTranslation] = useState<{ source: string; locale: string; text: string } | null>(null)
  useEffect(() => {
    let active = true
    void translateForLocale(children, locale).then(text => {
      if (active) setTranslation({ source: children, locale, text })
    }).catch(error => console.error("Business-name message translation failed", error))
    return () => { active = false }
  }, [children, locale])
  const text = translation?.source === children && translation.locale === locale ? translation.text : children
  const [before, after] = text.split(BUSINESS_NAME_TOKEN)
  return <span data-no-localize>{before}<span data-no-localize>{name}</span>{after}</span>
}
