import { useEffect, useState, type FormEvent } from "react"
import { useQuery } from "@tanstack/react-query"
import { Check, Eye, EyeOff, LoaderCircle, Mail } from "lucide-react"

import { ApiError } from "../api/client"
import { registrationApi } from "../api/registration"
import { Alert, AlertDescription } from "../components/ui/alert"
import { Button } from "../components/ui/button"
import {
  Card, CardContent, CardDescription, CardFooter, CardHeader, CardTitle,
} from "../components/ui/card"
import { Input } from "../components/ui/input"
import { Label } from "../components/ui/label"
import { TurnstileMark } from "../components/turnstile-logo"
import { useLocale } from "../locales/index"

export function RegistrationPage() {
  const { locale } = useLocale()
  const configuration = useQuery({
    queryKey: ["registration-configuration"], queryFn: registrationApi.configuration, retry: false,
  })
  const [token, setToken] = useState(() =>
    new URLSearchParams(window.location.hash.slice(1)).get("invitation") ?? "")
  const [email, setEmail] = useState("")
  const [code, setCode] = useState("")
  const [password, setPassword] = useState("")
  const [confirmation, setConfirmation] = useState("")
  const [revealed, setRevealed] = useState(false)
  const [stage, setStage] = useState<"email" | "verify" | "done">("email")
  const [pending, setPending] = useState<"code" | "registration" | null>(null)
  const [error, setError] = useState("")
  const [resendAt, setResendAt] = useState(0)
  const [remaining, setRemaining] = useState(0)
  const config = configuration.data
  const validInvitation = /^[A-Za-z0-9_-]{43}$/.test(token)
  const busy = pending !== null

  useEffect(() => {
    window.history.replaceState(window.history.state, "", window.location.pathname + window.location.search)
  }, [])
  useEffect(() => {
    if (!resendAt) return
    const tick = () => setRemaining(Math.max(0, Math.ceil((resendAt - Date.now()) / 1000)))
    tick()
    const timer = window.setInterval(tick, 1000)
    return () => window.clearInterval(timer)
  }, [resendAt])

  const report = (failure: unknown) => setError(failure instanceof ApiError
    ? failure.detail ?? failure.message
    : "网络连接失败，请检查网络后重试。")

  async function sendCode() {
    if (!config || busy) return
    setError("")
    setCode("")
    setPending("code")
    try {
      await registrationApi.code(token, email.trim(), locale)
      setEmail(email.trim())
      setStage("verify")
      setResendAt(Date.now() + config.resend_seconds * 1000)
    } catch (failure) {
      report(failure)
    } finally {
      setPending(null)
    }
  }

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!config || busy) return
    if (stage === "email") {
      await sendCode()
      return
    }
    setError("")
    if (password !== confirmation) {
      setError("两次输入的新密码不一致。")
      return
    }
    setPending("registration")
    try {
      await registrationApi.register({
        token, email, code, password, confirm_password: confirmation,
      })
      setStage("done")
      setToken("")
      setCode("")
      setPassword("")
      setConfirmation("")
    } catch (failure) {
      report(failure)
    } finally {
      setPending(null)
    }
  }

  return <div className="login-shell">
    <Card className="login-card registration-card">
      <CardHeader className="login-head">
        <span className="login-mark" aria-hidden="true"><TurnstileMark size={24} /></span>
        <CardTitle className="login-title">{stage === "done" ? "账号已开通" : "开通 Turnstile 账号"}</CardTitle>
        <CardDescription className="login-subtitle">
          {stage === "done" ? "请使用刚设置的邮箱和密码登录。" : "验证邀请邮箱，设置自己的登录密码。"}
        </CardDescription>
      </CardHeader>
      <CardContent className="login-body">
        {configuration.isPending && <p className="login-note" role="status">正在加载</p>}
        {configuration.error && <Alert><AlertDescription>无法读取注册配置。</AlertDescription></Alert>}
        {config && !config.available && <Alert><AlertDescription>注册服务尚未启用，请联系管理员。</AlertDescription></Alert>}
        {stage !== "done" && !validInvitation &&
          <Alert><AlertDescription>请从邀请邮件中的注册链接进入。</AlertDescription></Alert>}
        {stage !== "done" && config?.available && validInvitation && <form
          id="registration-form" className="login-form" onSubmit={submit}>
          <div className="login-field">
            <Label htmlFor="registration-email">邮箱地址</Label>
            <Input id="registration-email" type="email" autoComplete="email" value={email}
              required maxLength={255} readOnly={stage === "verify"} disabled={busy}
              onChange={(event) => setEmail(event.target.value)} />
          </div>
          {stage === "verify" && <>
            <div className="login-field">
              <Label htmlFor="registration-code">邮箱验证码</Label>
              <Input id="registration-code" autoComplete="one-time-code" inputMode="numeric"
                pattern="[0-9]{6}" maxLength={config.code_length} placeholder="输入验证码"
                value={code} required disabled={busy}
                onChange={(event) => setCode(event.target.value.replace(/\D/g, "").slice(0, config.code_length))} />
              <div className="registration-code-actions">
                <small>{remaining > 0 ? <>
                  <span data-no-localize>{remaining}</span>{" "}<span>秒后可重发</span>
                </> : <>
                  <span data-no-localize>{config.code_validity_seconds / 60}</span>{" "}<span>分钟内有效</span>
                </>}</small>
                <Button type="button" variant="ghost" className="registration-resend"
                  disabled={busy || remaining > 0} onClick={() => void sendCode()}>重新发送验证码</Button>
              </div>
            </div>
            <div className="login-field">
              <Label htmlFor="registration-password">密码</Label>
              <div className="login-password">
                <Input id="registration-password" type={revealed ? "text" : "password"}
                  autoComplete="new-password" value={password} required disabled={busy}
                  minLength={config.minimum_password_length} maxLength={config.maximum_password_length}
                  onChange={(event) => setPassword(event.target.value)} />
                <button type="button" className="login-reveal" aria-label={revealed ? "隐藏密码" : "显示密码"}
                  aria-pressed={revealed} disabled={busy} onClick={() => setRevealed(!revealed)}>
                  {revealed ? <EyeOff size={15} /> : <Eye size={15} />}
                </button>
              </div>
              <small className="registration-password-hint">
                <span>密码至少</span>{" "}<span data-no-localize>{config.minimum_password_length}</span>{" "}<span>个字符</span>
              </small>
            </div>
            <div className="login-field">
              <Label htmlFor="registration-confirmation">确认密码</Label>
              <Input id="registration-confirmation" type="password" autoComplete="new-password"
                value={confirmation} required disabled={busy} maxLength={config.maximum_password_length}
                onChange={(event) => setConfirmation(event.target.value)} />
            </div>
          </>}
          {error && <p className="login-error" role="alert">{error}</p>}
        </form>}
        {stage === "done" && <div className="registration-success" role="status"><Check size={32} aria-hidden="true" /></div>}
      </CardContent>
      <CardFooter className="login-actions">
        {stage !== "done" && config?.available && validInvitation &&
          <Button type="submit" form="registration-form" className="login-submit"
            disabled={busy || !email || stage === "verify" && code.length !== config.code_length}>
            {busy ? <LoaderCircle className="spin" size={16} /> : <Mail size={16} />}
            {busy ? pending === "code" ? "正在发送…" : "正在注册…"
              : stage === "email" ? "获取邮箱验证码" : "完成注册"}
          </Button>}
        <a className="registration-back" href="/">返回登录</a>
      </CardFooter>
    </Card>
  </div>
}
