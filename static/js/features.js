// ==================== 功能开关（R2）====================
// 本地模式只保留 DFU 烧录、设备搜索、固件烧录（含回读校验）、配置生成器四项能力。
// 页面启动时拉一次 /api/features，按结果隐藏入口与卡片 —— 被裁剪的模块不会
// 留下点进去报错的死链，也不会留下空白面板。
//
// 用法：
//   HTML 上标注 data-feature="backup_restore"，功能关闭时该元素整体隐藏；
//   需要「任一功能可用即显示」时用 data-feature-any="a,b"；
//   JS 里用 Features.enabled('firmware_compile') 做判断。
const Features = {
    _state: null,
    _ready: null,

    async load(force) {
        if (this._ready && !force) return this._ready;
        this._ready = (async () => {
            try {
                const resp = await fetch('/api/features');
                if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                this._state = await resp.json();
            } catch (e) {
                // 取不到就按「全开」处理，避免接口异常时页面变成空的
                console.warn('功能开关加载失败，按全部可用处理:', e);
                this._state = { mode: 'unknown', features: {} };
            }
            return this._state;
        })();
        return this._ready;
    },

    get state() { return this._state || { mode: 'unknown', features: {} }; },

    get mode() { return this.state.mode; },

    get isLocal() { return this.state.mode === 'local'; },

    enabled(name) {
        const map = this.state.features || {};
        // 未知功能名按可用处理：新增功能忘记登记时不至于被误隐藏
        return name in map ? !!map[name] : true;
    },

    anyEnabled(names) {
        return (names || []).some(name => this.enabled(name));
    },

    // 按 data-feature / data-feature-any 隐藏被裁剪的入口
    applyToDOM(root) {
        const scope = root || document;
        scope.querySelectorAll('[data-feature]').forEach(el => {
            const name = el.getAttribute('data-feature');
            const ok = this.enabled(name);
            el.hidden = !ok;
            el.classList.toggle('feature-hidden', !ok);
        });
        scope.querySelectorAll('[data-feature-any]').forEach(el => {
            const names = (el.getAttribute('data-feature-any') || '')
                .split(',').map(s => s.trim()).filter(Boolean);
            const ok = this.anyEnabled(names);
            el.hidden = !ok;
            el.classList.toggle('feature-hidden', !ok);
        });
        document.body.setAttribute('data-mode', this.mode);
    },

    // 当前页面被裁剪时，返回第一个还可用的页面，避免停在空白页上
    firstAvailablePage(order) {
        const pages = order || ['firmware', 'config-generator', 'settings'];
        for (const page of pages) {
            if (this.pageEnabled(page)) return page;
        }
        return 'settings';
    },

    // 页面 ↔ 功能 的映射。侧边栏入口与页面可见性共用这张表。
    pageEnabled(pageId) {
        const map = {
            'resources': ['resource_monitor', 'device_search'],
            'firmware': ['firmware_flash', 'dfu_flash', 'firmware_compile'],
            'firmware-update': ['firmware_update'],
            'config': ['board_config'],
            'settings': null,              // 设置页永远可用
            'klipper-parser': ['klipper_parser'],
            'config-generator': ['config_generator'],
        };
        const names = map[pageId];
        if (names === null || names === undefined) return true;
        return this.anyEnabled(names);
    }
};
