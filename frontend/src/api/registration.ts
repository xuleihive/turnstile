import { request, writeJson } from "./client"
import type { LocalePreference } from "../locales/index"

export type RegistrationConfiguration = {
  available: boolean
  minimum_password_length: number
  maximum_password_length: number
  code_length: number
  code_validity_seconds: number
  resend_seconds: number
}

export const registrationApi = {
  configuration: () => request<RegistrationConfiguration>("/api/v1/auth/registration/config"),
  code: (token: string, email: string, locale: LocalePreference) =>
    writeJson<{ sent: true }>("/api/v1/auth/registration/code", { token, email, locale }),
  register: (value: {
    token: string; email: string; code: string; password: string; confirm_password: string
  }) => writeJson<{ registered: true }>("/api/v1/auth/registration", value),
}
