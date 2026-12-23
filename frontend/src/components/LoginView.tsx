import { useState, type FormEvent } from 'react';
import type { AppConfig, BrandMeta } from '../types';
import { api } from '../lib/api';

interface LoginViewProps {
  config: AppConfig | null;
  onSuccess: (user: string) => void;
}

export function LoginView({ config, onSuccess }: LoginViewProps) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const singleBrand: BrandMeta | undefined =
    config?.mode === 'single'
      ? config.brands.find((b) => b.id === config.single_agent) || config.brands[0]
      : undefined;
  const defaultBrand =
    singleBrand || config?.brands.find((b) => b.id === 'antigravity');

  const title = singleBrand ? `${singleBrand.label} Remote` : 'Agent Remote Control';
  const subtitle = singleBrand ? singleBrand.badge : '远程任务控制台 · 本地代理网关';

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!password) {
      setError('请输入访问密码');
      return;
    }
    setSubmitting(true);
    setError('');
    try {
      const res = await api.login(username.trim(), password);
      onSuccess(res.user);
    } catch (err) {
      setError(err instanceof Error ? err.message : '登录失败');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <main className="login-screen">
      <section className="login-card" aria-label="登录工作台">
        <div className="login-brand">
          <div className="login-logo">
            <img
              src={
                defaultBrand?.icon ||
                (window as { __ARC_ICONS__?: Record<string, string> }).__ARC_ICONS__?.antigravity ||
                'icons/antigravity.png'
              }
              alt=""
              width={44}
              height={44}
            />
          </div>
          <div>
            <h1 className="login-title">{title}</h1>
            <p className="login-sub">{subtitle}</p>
          </div>
        </div>

        <form className="login-form" onSubmit={handleSubmit}>
          <label className="field-label">
            <span>用户名（可留空仅凭密码匹配）</span>
            <input
              className="field-input"
              type="text"
              autoComplete="username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              placeholder={singleBrand ? singleBrand.id : '默认 admin（可留空）'}
            />
          </label>
          <label className="field-label">
            <span>访问密码</span>
            <input
              className="field-input"
              type="password"
              autoComplete="current-password"
              required
              autoFocus
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="输入访问密码"
            />
          </label>
          {error ? <div className="login-err" role="alert">{error}</div> : null}
          <button type="submit" className="btn-primary" disabled={submitting}>
            {submitting ? '正在验证...' : '进入工作台'}
          </button>
        </form>
      </section>
    </main>
  );
}
