// ==================== 国际化 (i18n) 框架 ====================
// 语言包机制：新增语种只需在 static/i18n/ 放一个 <lang>.json，
// 并在后端 src/i18n.py 的 SUPPORTED_LANGUAGES 里登记 —— 业务代码不用改。
//
// 语言选择优先级：localStorage（用户在本机选过的）→ 浏览器语言 → zh-CN。
// 选择后会同步给后端，使后端返回的提示信息、启动器控制台文案也用同一语言。
const I18n = {
    _lang: 'zh-CN',
    _strings: {},
    _fallback: {},
    _available: ['zh-CN', 'en', 'ru'],
    FALLBACK_LANG: 'zh-CN',

    async init() {
        await this._loadAvailable();
        this._lang = this._resolve(localStorage.getItem('firmwareToolLang')
            || navigator.language || this.FALLBACK_LANG);
        await this._load(this._lang);
        if (this._lang !== this.FALLBACK_LANG) {
            try {
                const resp = await fetch(`/static/i18n/${this.FALLBACK_LANG}.json`);
                this._fallback = await resp.json();
            } catch (e) { /* 回退包取不到就只用当前语种 */ }
        }
        this.applyToDOM();
        this._renderSelector();
        document.documentElement.setAttribute('lang', this._lang);
    },

    // 把任意语言标签归一到受支持的语种（en-US → en，zh-TW → zh-CN，ru-RU → ru）
    _resolve(value) {
        const raw = String(value || '').trim().replace('_', '-');
        if (!raw) return this.FALLBACK_LANG;
        const exact = this._available.find(l => l.toLowerCase() === raw.toLowerCase());
        if (exact) return exact;
        const primary = raw.split('-')[0].toLowerCase();
        const partial = this._available.find(l => l.split('-')[0].toLowerCase() === primary);
        return partial || this.FALLBACK_LANG;
    },

    async _loadAvailable() {
        try {
            const resp = await fetch('/api/i18n/languages');
            if (!resp.ok) return;
            const data = await resp.json();
            if (data && Array.isArray(data.languages) && data.languages.length) {
                this._languages = data.languages;
                this._available = data.languages.map(item => item.code);
            }
        } catch (e) { /* 接口不可用时用内置列表 */ }
    },

    async _load(lang) {
        try {
            const resp = await fetch(`/static/i18n/${lang}.json`);
            this._strings = await resp.json();
        } catch (e) {
            this._strings = {};
        }
    },

    get lang() { return this._lang; },

    get languages() {
        return this._languages
            || this._available.map(code => ({ code, name: code }));
    },

    t(key, params) {
        let str = this._strings[key] || this._fallback[key] || key;
        if (params) {
            Object.entries(params).forEach(([k, v]) => {
                str = str.split(`{${k}}`).join(v);
            });
        }
        return str;
    },

    // 后端返回体里带了 *_key / *_params 时，用本地语言包重新渲染同一条消息，
    // 这样即使后端按请求头选错语言，页面显示的仍是用户选的语言。
    fromPayload(payload, field) {
        if (!payload) return '';
        const key = payload[`${field}_key`];
        if (key && (this._strings[key] || this._fallback[key])) {
            return this.t(key, payload[`${field}_params`]);
        }
        return payload[field] || '';
    },

    applyToDOM(root) {
        const scope = root || document;
        scope.querySelectorAll('[data-i18n]').forEach(el => {
            const key = el.getAttribute('data-i18n');
            if (key) el.textContent = this.t(key);
        });
        scope.querySelectorAll('[data-i18n-placeholder]').forEach(el => {
            const key = el.getAttribute('data-i18n-placeholder');
            if (key) el.placeholder = this.t(key);
        });
        scope.querySelectorAll('[data-i18n-title]').forEach(el => {
            const key = el.getAttribute('data-i18n-title');
            if (key) el.title = this.t(key);
        });
    },

    _renderSelector() {
        const sel = document.getElementById('langSelect');
        if (!sel) return;
        sel.innerHTML = this.languages
            .map(item => `<option value="${item.code}">${item.name || item.code}</option>`)
            .join('');
        sel.value = this._lang;
    },

    async setLang(lang) {
        const resolved = this._resolve(lang);
        localStorage.setItem('firmwareToolLang', resolved);
        // 同步给后端，让 API 提示语与启动器文案跟着切换
        try {
            await fetch('/api/i18n/language', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ language: resolved })
            });
        } catch (e) { /* 后端同步失败不影响前端切换 */ }
        location.reload();
    }
};

function t(key, params) { return I18n.t(key, params); }
