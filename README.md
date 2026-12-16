# TestAgent Cloud 沙盒服务

## 前置需求

1. 后台启动一个 OpenSandbox 服务，并不额外设置 API Key
2. 后台启动一个注册表 (容器仓库) 服务，可以参考下方的 compose 文件

```yaml
services:
  registry:
    image: registry:3
    container_name: registry-test
    restart: unless-stopped
    ports:
      - "5000:5000"

  registry-ui:
    image: joxit/docker-registry-ui:latest
    container_name: registry-test-ui
    restart: unless-stopped
    ports:
      - "5050:80"
    environment:
      - SINGLE_REGISTRY=true
      - REGISTRY_TITLE=Local Docker Registry
      - NGINX_PROXY_PASS_URL=http://registry-test:5000
      - DELETE_IMAGES=true
      - SHOW_CONTENT_DIGEST=true
```

3. 本地准备一个可以用于测试的 docker 镜像

4. 本地准备一个 FileBrowser Quantum，可以参考下方的 compose 文件和配置文件，注意需要预先在本地创建卷，并将 config.yaml 文件放置在卷中

compose 文件

```yaml
services:
  filebrowser-v2:
    image: gtstef/filebrowser:2.1.0-stable

    user: "0:0"

    ports:
      - "8082:80"

    restart: unless-stopped

    volumes:
      - type: volume
        source: testagent-cloud-pvc
        target: /files

    environment:
      - "FILEBROWSER_CONFIG=/files/filebrowser/config-v2.yaml" # using our config file at ./data/config.yaml

    logging:
      driver: json-file
      options:
        max-size: "100m"
        max-file: "10"

volumes:
  testagent-cloud-pvc:
    external: true
```

配置文件
```yaml
server:
  searchResultsLimit: 100                 # 所有文件源的搜索结果数量上限，硬上限为 5000 (默认：1000)；快速搜索默认为 100，高级搜索默认为 500；大小查看器仍限制为 200。 validate:gte=1,lte=5000
  minSearchLength: 3                      # 开始搜索所需的最短查询字符串长度 (默认：3)
  disableUpdateCheck: true                # 禁用后端更新检查服务
  numImageProcessors: 4                   # 用于生成预览的并发图像处理任务数量，默认为 4。
  disablePreviews: true                   # 禁用所有预览缩略图，改用简单图标
  disablePreviewResize: false             # 禁用预览尺寸调整，以加快低速连接下的加载速度
  disableTypeDetectionByHeader: true      # 禁用通过文件头检测文件类型，适用于文件系统较慢的情况。
  logging:
    - levels: "info"                      # 启用的日志级别列表，以分隔符连接 (例如 "info|warning|error|debug")
      apiLevels: "info"                   # API 启用的日志级别列表 (例如 "info|warning|error")
      output: "stdout"                    # 日志输出位置 (例如 "stdout" 或 "path/to/file.log")
      noColors: false                     # 禁用日志输出颜色
      json: false                         # 以 JSON 格式输出
      utc: false                          # 日志使用 UTC 时间而非本地时间。
      apiFilter: ""                       # 正则表达式过滤器，匹配的完整 API 路径不记录日志 (例如 '/user\?id\=self')。默认为 '^/health|^/favicon.ico|^/static|^/public/static'
  sources:                                # 校验规则：validate:required,dive
    - path: "/files"                      # 文件系统路径 (可以是相对路径)。 validate:required
      name: "根目录"                       # 显示名称
      config:
        denyByDefault: false              # 默认拒绝访问，除非明确创建了允许访问的规则。
        private: false                    # 将文件源设为私有，目前仅意味着不允许分享。
        readOnly: false                   # 只读文件源，禁止通过界面、WebDAV 和 API 进行修改。
        disabled: false                   # 禁用该文件源，无需将其从配置文件中移除
        rules:                            # 应用于指定路径的项目规则列表
          - neverWatchPath: ""            # 首次扫描时为该目录建立索引，使其可被搜索，但之后不再重新建立索引。
            includeRootItem: ""           # 根目录层级仅包含指定的项目
            fileStartsWith: ""            #  (全局) 排除以指定前缀开头的文件，例如 "archive-" 或 "backup-"
            folderStartsWith: ""          #  (全局) 排除以指定前缀开头的目录，例如 "archive-" 或 "backup-"
            fileEndsWith: ""              #  (全局) 排除以指定后缀结尾的文件，例如 ".jpg" 或 ".txt"
            folderEndsWith: ""            #  (全局) 排除以指定后缀结尾的目录，例如 ".thumbnails" 或 ".git"
            folderPath: ""                #  (全局) 排除与指定路径匹配的目录，例如 "/path/to/folder" 或 "/path/to/folder/subfolder"
            filePath: ""                  #  (全局) 排除与指定路径匹配的文件，例如 "/path/to/file.txt" 或 "/path/to/file.txt/subfile.txt"
            fileName: ""                  #  (全局) 排除与指定名称匹配的文件，例如 "file.txt" 或 "test.csv"
            folderName: ""                #  (全局) 排除与指定名称匹配的目录，例如 "folder" 或 "subfolder"
            viewable: true                # 允许在界面中查看，但不纳入索引
            ignoreHidden: false           # 仅排除隐藏文件和目录
            ignoreZeroSizeFolders: false  # 仅排除大小为 0 的目录
            ignoreSymlinks: false         # 排除符号链接
        defaultUserScope: "/"             # 默认为索引根目录 "/"，应与 path 下的目录匹配
        defaultEnabled: true              # 是否将此文件源作为新用户的默认文件源？
        createUserDir: false              # 在 defaultUserScope + 用户名对应的路径下为每个用户创建专属目录
        useLogicalSize: false             # 按逻辑大小而不是磁盘占用量 (du -sh) 计算大小；空目录大小为 0 字节。
        defaultPermissions:               # 此文件源中新用户访问范围的默认权限模板 (也通过访问设置进行全局同步)。
          view: false
          download: false
          modify: false
          delete: false
          create: false
          configured: false               # 显式设置权限时为 true (允许有意拒绝所有权限)
  cacheDir: "tmp"                         # 缓存目录路径，用于缩略图及其他缓存文件
  cacheDirCleanup: true                   # 是否自动清理缓存目录。注意：Docker 还必须挂载持久化卷才能持久保存缓存 (默认：false)
  cacheDirMaxSizeMB: 0                    # 预览缓存 (cacheDir/diskcache)的最大容量，单位 MB。超出后删除最近最少使用的文件。0 表示不限制 (默认：0)
  maxArchiveSize: 5                       # 压缩或解压的最大大小，单位 GB。0 表示不限制 (默认：20)
  filesystem:                             # 文件系统设置
    createFilePermission: "644"           # Unix 权限，例如 644、755、2755 (默认：644) validate:required,file_permission
    createDirectoryPermission: "755"      # Unix 权限，例如 755、2755、1777 (默认：755) validate:required,file_permission
  indexSqlConfig:                         # 索引数据库 SQL 配置
    batchSize: 1500                       # 单个事务批量处理的项目数量，通常为 500–5000。越大越快，但可能占用更多内存。
    cacheSizeMB: 32                       # SQLite 缓存大小，单位 MB
    walMode: false                        # 启用更复杂的 WAL 日志模式。速度较慢、内存占用较多，但更适合用户持续活动的部署环境。
    disableReuse: false                   # 启用后每次启动都创建新的索引数据库。
    startupIntegrityCheck: "quickCheck"   # 启动时检查索引数据库完整性的方法 (默认：quickCheck) validate:omitempty,oneof=quickCheck probe off
  database:                               # SQLite 数据库配置
    path: "/files/filebrowser/database.sqlite"
                                          # SQLite 数据库文件路径
    migrateFrom: "/files/filebrowser/database.db"
                                          # 用于迁移的旧版数据库文件路径 (可选)
    activity:                             # 活动审计日志配置
      disabled: true                      # 禁用语义化活动审计日志 (默认：false)
      retentionDays: 30                   # 清除超过指定天数的活动记录 (默认 30)
      flushIntervalSeconds: 10            # 缓冲区刷新间隔，单位秒 (默认 10)
      maxBufferSize: 10000                # 触发立即刷新前的最大内存缓冲区大小 (默认 10000)
    quotas:                               # 配额计数器批量刷新配置
      flushIntervalSeconds: 10            # 默认 10
      flushMaxBuffers: 500                # 默认 500
auth:
  tokenExpirationHours: 144               # 每个 Web 界面会话令牌的有效时长，单位小时。默认为 2 小时。
  methods:
    proxy:                                # 校验规则：validate:omitempty
      enabled: false                      # 是否启用此认证方式。
      adminGroup: ""                      # 若设置，该组中的用户将获得管理员权限
      userGroups:                         # 若设置，仅允许这些组中的用户登录；其他用户即使凭证有效也会被拒绝。
      groupsClaim: ""                     # 读取用户组的 JSON 字段名称，默认为 "groups"
      userIdentifier: ""                  # 用作用户名的字段值。OIDC 默认为 "preferred_username"，JWT 默认为 "sub"；其他常见值为 "email"、"username" 或 "phone"
      disableVerifyTLS: false             # 禁用 TLS 验证 (不安全，仅用于测试)
      logoutRedirectUrl: ""               # 若提供认证服务的注销 URL，FileBrowser 也会重定向至该 URL，并保留自定义注销查询参数。
      header: ""                          # 认证所需的请求头。安全警告：FileBrowser 会直接信任请求头中的值并将其作为用户名。
    noauth: false                         # 若为 true，则覆盖其他所有认证方式并禁用认证
    password:                             # 校验规则：validate:omitempty
      enabled: true
      adminUsername: "admin"              # 敏感信息：自动分配的管理员用户名。未设置时默认为 "admin"。
      adminPassword: "admin"              # 敏感信息：自动分配的管理员账户密码。若设置，将在启动时重置。
      minLength: 5                        # 密码的最小长度，默认为 5。 validate:omitempty
      signup: false                       # 启用后允许在登录页面注册 (不安全)。 validate:omitempty
      recaptcha:                          # reCAPTCHA 配置。配置后登录页将显示复选框验证。 validate:omitempty
        host: ""                          # Google reCAPTCHA 地址，例如 https://www.google.com/recaptcha/api.js validate:required
        key: ""                           # v2 站点密钥 validate:required
        secret: ""                        # 敏感信息：v2 私密密钥 validate:required
      enforcedOtp: false                  # 若为 true，所有密码认证用户必须使用 TOTP；否则用户可自行选择是否启用 TOTP。
    oidc:                                 # 校验规则：validate:omitempty
      enabled: false                      # 是否启用此认证方式。
      adminGroup: ""                      # 若设置，该组中的用户将获得管理员权限
      userGroups:                         # 若设置，仅允许这些组中的用户登录；其他用户即使凭证有效也会被拒绝。
      groupsClaim: "groups"               # 读取用户组的 JSON 字段名称，默认为 "groups"
      userIdentifier: "preferred_username" # 用作用户名的字段值。OIDC 默认为 "preferred_username"，JWT 默认为 "sub"；其他常见值为 "email"、"username" 或 "phone"
      disableVerifyTLS: false             # 禁用 TLS 验证 (不安全，仅用于测试)
      logoutRedirectUrl: ""               # 若提供认证服务的注销 URL，FileBrowser 也会重定向至该 URL，并保留自定义注销查询参数。
      clientId: ""                        # 敏感信息：OIDC 应用的客户端 ID
      clientSecret: ""                    # 敏感信息：OIDC 应用的客户端密钥
      issuerUrl: ""                       # OIDC 提供方的授权 URL
      scopes: "openid email profile"      # 向 OIDC 提供方请求的授权范围
    ldap:                                 # 校验规则：validate:omitempty
      enabled: false                      # 是否启用此认证方式。
      adminGroup: ""                      # 若设置，该组中的用户将获得管理员权限
      userGroups:                         # 若设置，仅允许这些组中的用户登录；其他用户即使凭证有效也会被拒绝。
      groupsClaim: ""                     # 读取用户组的 JSON 字段名称，默认为 "groups"
      userIdentifier: ""                  # 用作用户名的字段值。OIDC 默认为 "preferred_username"，JWT 默认为 "sub"；其他常见值为 "email"、"username" 或 "phone"
      disableVerifyTLS: false             # 禁用 TLS 验证 (不安全，仅用于测试)
      logoutRedirectUrl: ""               # 若提供认证服务的注销 URL，FileBrowser 也会重定向至该 URL，并保留自定义注销查询参数。
      server: ""                          # LDAP 服务器的 scheme://host:port (例如 ldap://localhost:389)
      baseDN: ""                          # LDAP 搜索基准 DN (例如 dc=ldap,dc=goauthentik,dc=io)
      userDN: ""                          # 服务账户的绑定 DN (例如 cn=admin,ou=users,dc=ldap,dc=goauthentik,dc=io)
      userPassword: ""                    # 敏感信息：LDAP 服务账户的绑定密码
      userFilter: ""                      # 根据用户名查找用户的搜索过滤器。默认为 (&(cn=%s)(objectClass=user))；对于其他目录服务可改用 (email=%s) 或 (sAMAccountName=%s) 等。
    jwt:                                  # 校验规则：validate:omitempty
      enabled: false                      # 是否启用此认证方式。
      adminGroup: ""                      # 若设置，该组中的用户将获得管理员权限
      userGroups:                         # 若设置，仅允许这些组中的用户登录；其他用户即使凭证有效也会被拒绝。
      groupsClaim: ""                     # 读取用户组的 JSON 字段名称，默认为 "groups"
      userIdentifier: ""                  # 用作用户名的字段值。OIDC 默认为 "preferred_username"，JWT 默认为 "sub"；其他常见值为 "email"、"username" 或 "phone"
      disableVerifyTLS: false             # 禁用 TLS 验证 (不安全，仅用于测试)
      logoutRedirectUrl: ""               # 若提供认证服务的注销 URL，FileBrowser 也会重定向至该 URL，并保留自定义注销查询参数。
      header: ""                          # 用于查找 JWT 令牌的 HTTP 请求头 (例如 X-JWT-Assertion)。默认为 "X-JWT-Assertion"
      secret: ""                          # 敏感信息：验证 JWT 令牌签名的共享密钥或字节数据 (必填，例如 PUBLIC KEY、RSA PUBLIC KEY、EC PUBLIC KEY 或 CERTIFICATE)
      algorithm: ""                       # JWT 签名算法 (HS256、HS384、HS512、RS256、ES256)。默认为 "HS256"
    passkey:                              # 校验规则：validate:omitempty
      enabled: false                      # 是否启用通行密钥 (Passkey)多因素认证
      rpDisplayName: ""                   # 依赖方 (RP)显示名称 (默认为前端名称)
      rpId: ""                            # 依赖方 ID；为空时自动根据基础 URL 的主机名生成
      rpOrigins:                          # 允许的来源；为空时自动根据基础 URL 生成
      loginButtonText: ""                 # 自定义通行密钥登录按钮文本
# key: "8c7f4d2a9e61b3f05a47d8c2196e4fbb7a51c3902d8e6f14c3b97a25d0e8f461"
                                          # 敏感信息：JWT 令牌的 HMAC 密钥。如果未通过配置或环境变量设置，则自动生成并保存到应用数据库。
  totpSecret: ""                          # 敏感信息：用于加密 TOTP 密钥的密钥
frontend:
  name: "TestAgent 云端沙箱产物管理"         # 显示名称，PWA 安装名称最多 30 个字符
  disableDefaultLinks: false              # 禁用侧边栏中的默认链接
  disableUsedPercentage: false            # 禁用侧边栏中各文件源的已使用空间百分比显示
#  externalLinks:
#    - text: "(untracked)"                 # 链接显示文本 validate:required
#      title: "untracked"                  # 鼠标悬停时显示的标题
#      url: "https://github.com/gtsteffaniak/filebrowser/releases/" # 链接目标 URL validate:required
#    - text: "Help"                        # 链接显示文本 validate:required
#      title: ""                           # 鼠标悬停时显示的标题
#      url: "help prompt"                  # 链接目标 URL validate:required
  disableNavButtons: false                # 禁用侧边栏中的导航按钮
  styling:
    disableEventThemes: true              # 禁用基于活动或节日的主题
    customCSS: ""                         # 若提供有效 CSS 文件路径，则将该样式应用于所有用户 (例如 "reduce-rounded-corners.css")
    lightBackground: "#f5f5f5"            # 指定有效的 CSS 颜色属性值，作为浅色模式背景色
    darkBackground: "#141D24"             # 指定有效的 CSS 颜色属性值，作为深色模式背景色
#    customThemes:                         # 自定义 CSS 文件列表，用户可选择主题来覆盖默认样式。键名为 "default" 的主题将作为默认选项。
#      alternative:
#        description: "Reduce rounded corners" # 在界面中显示的主题描述。
#        css: "reduce-rounded-corners.css" # 该主题使用的 CSS 文件路径及文件名。
#      default:
#        description: "The default theme"  # 在界面中显示的主题描述。
#        css: ""                           # 该主题使用的 CSS 文件路径及文件名。
  favicon: ""                             # 前端网站图标 (favicon)的文件路径
  description: "TestAgent 云端沙箱产物管理"  # 显示在 HTML head 的 meta description 中的描述
  loginIcon: ""                           # 登录页面图标的图像文件路径
  loginButtonText: ""                     # 登录按钮显示的文本
  oidcLoginButtonText: ""                 # OIDC 登录按钮显示的文本
  disablePWAInstall: true                 # 禁用侧边栏中的 PWA 安装按钮
userDefaults:                             # 可选的注册及 CLI 默认设置；各用户自己的设置通过界面管理
  sidebar:
    disableQuickToggles: false            # 禁用侧边栏中的快捷切换开关
    hideFileActions: false                # 隐藏侧边栏中的文件操作
    disableHideOnPreview: false           # 预览文件时保持侧边栏打开 (原 preview.disableHideSidebar)
    sticky: true                          # 导航时保持侧边栏打开
    hideFiles: false                      # 隐藏侧边栏树形导航中的文件，为 true 时只显示目录
    showTools: true                       # 显示类别为 "tool" 的侧边栏链接；默认为 true
  listing:
    deleteWithoutConfirming: false        # 删除文件时不要求确认
    promptRightCloseButton: false         # 在提示框右侧显示关闭按钮
    dateFormat: true                      # false 时显示相对时间，true 时显示精确时间戳
    showHidden: true                      # 在界面中显示隐藏文件。在 Windows 上包括以点开头的文件及 Windows 隐藏文件
    quickDownload: true                   # 显示一键下载图标
    showSelectMultiple: false             # 在桌面端显示多文件选择功能
    singleClick: false                    # 单击打开目录，同时允许鼠标中键在新标签页打开
    hideFileExt: ""                       # 在界面中隐藏的文件扩展名列表，以空格分隔
    showCopyPath: false                   # 在右键菜单中显示复制路径按钮
    showTypeColumn: false                 # 在列表和紧凑视图中显示类型列
    showCreationDateColumn: false         # 在列表和紧凑视图中显示创建日期列
    deleteAfterArchive: false             # 成功创建或解压压缩包后删除源文件
    viewMode: "normal"                    # 使用的视图模式，例如 normal、list、grid 或 compact
    gallerySize: 3                        # 0–9，图库缩略图的大小等级
    newFileTemplate:                      # 用作新建文件模板的自定义文件名列表
      - ""
  preview:
    image: false                          # 显示图像文件缩略图
    video: false                          # 显示视频文件缩略图
    audio: false                          # 显示音频文件缩略图
    motionVideoPreview: false             # 鼠标悬停在视频缩略图上时预览多个视频帧
    office: false                         # 显示 Office 文件缩略图
    popup: false                          # 鼠标悬停在缩略图上时显示更大的弹出式预览
    disablePreviewExt: ""                 # 禁用预览的文件扩展名列表，以逗号分隔
    highQuality: false                    # 使用高质量预览缩略图
    folder: false                         # 为包含可预览内容的目录显示缩略图
    models: false                         # 显示 3D 模型文件的实时缩略图
  fileViewer:
    autoplayMedia: false                  # 在预览中自动播放媒体文件
    disableViewingExt: ""                 # 禁止查看的文件扩展名列表，以逗号分隔
    disableOnlyOfficeExt: ".md .txt .pdf .html .xml"
                                          # 禁用 OnlyOffice 编辑器的文件扩展名列表
    preferEditorForMarkdown: false        # Markdown 文件优先使用编辑器而非 Markdown 查看器
    debugOffice: false                    # 调试 OnlyOffice 编辑器
  search:
    disableOptions: false                 # 禁用搜索栏中的搜索选项
  ui:
    darkMode: true                        # 主题偏好："auto" (跟随系统)、"dark" (深色)或 "light" (浅色)
    themeColor: "var(--blue)"             # 使用的主题色，例如 #ff0000、var(--red)、var(--purple) 等
    customTheme: ""                       # 从自定义主题配置中选用的主题名称
    locale: "zh-CN"                       # 使用的语言，例如 de、en 或 fr
  fileLoading:
    maxConcurrentUpload: 10
    uploadChunkSizeMb: 10
    clearAll: false
    downloadChunkSizeMb: 0
    uploadStallTimeoutSeconds: 10         # 上传在无进度的情况下暂停前的等待秒数，0 表示使用默认值 (10)
  account:
    permissions:
      api: true                           # 允许访问 API
      admin: true                         # 允许管理员访问
      share: true                         # 允许分享文件
      realtime: true                      # 允许实时更新
    lockPassword: false                   # 禁止用户修改自己的密码
    requirePasswordChange: false          # 强制用户在下一次密码登录时修改密码
    disableSettings: false                # 禁止用户查看设置页面
    loginMethod: "password"               # 使用的登录方式，例如 password、proxy、oidc
    disableUpdateNotifications: true      # 禁用管理员用户的更新通知横幅
    showAdvancedProfile: false            # 在用户个人资料页面显示高级设置
integrations:
  office:                                 # 校验规则：validate:omitempty
    url: ""                               # Office 编辑器 (OnlyOffice Document Server 或 Collabora Online)的 URL，必须能够被用户访问。 validate:required
    internalUrl: ""                       # 可选的内部地址，供 FileBrowser 服务端与 Office 编辑器通信，可用于绕过代理。
    secret: ""                            # 敏感信息：仅用于 OnlyOffice，与 Document Server 共享的 JWT 密钥。Collabora 不使用此项：编辑会话使用从 auth.key 派生的密钥签名，Collabora 通过 storage.wopi.host 允许列表信任 FileBrowser，必须将 FileBrowser 的主机加入该列表。 validate:required_unless=Product collabora
    viewOnly: false                       # Office 编辑器的仅查看模式
  media:                                  # 校验规则：validate:omitempty
    ffmpegPath: ""                        # 包含 ffmpeg 和 ffprobe 的目录路径 (例如 /usr/local/bin)
http:
  socket: ""                              # 监听的套接字，例如 /var/run/filebrowser.sock
  tlsKey: ""                              # TLS 密钥文件路径
  tlsCert: ""                             # TLS 证书文件路径
  port: 80                                # 监听端口
  listen: ""                              # 监听地址 (默认：0.0.0.0)
  baseURL: "/"                            # 服务的基础 URL，即服务运行所在的子路径。
  externalUrl: ""                         # 若设置，分享链接将使用此地址 (例如 http://mydomain.com)
  internalUrl: ""                         # 若设置，集成服务将使用此基础域名与 FileBrowser 通信 (例如 http://localhost:8080)
  disableWebDAV: true                     # 禁用 WebDAV 支持 (默认：false)
  trustProxyHeaders: false                # 信任反向代理传递的 X-Forwarded-* 和 X-Real-IP 请求头 (默认：false)
  trustedProxies:                         # 可信代理的 IP/CIDR 列表；仅当套接字对端匹配其中一项时，才信任转发的客户端请求头 (默认：空，即忽略转发请求头)
  unixSocketTrustedUIDs:                  # UnixSocketTrustedUIDs 与 UnixSocketTrustedGIDs 指定允许在文件系统 http.socket 监听器上提交转发请求头的对端凭证 (Linux SO_PEERCRED)，续见下一行。
  unixSocketTrustedGIDs:                  # 允许提交 X-Forwarded-*。两者均为空时，不信任对端，除非 UnixSocketTrustAllLocalPeers 为 true (旧版兼容行为；启动时记录警告)。GID 允许列表信任具有该 GID 的所有对端，而非仅信任某一个反向代理进程。抽象套接字 (@name)始终不信任转发请求头。
  unixSocketTrustAllLocalPeers: false     # 默认 false：当允许列表为空时，设为 true 可信任任何本地文件系统套接字对端传递的转发请求头
  socketFileMode: ""                      # 文件系统 http.socket 的八进制权限模式 (默认 "0660")；抽象套接字忽略此项
  socketGroup: ""                         # 套接字文件的可选组名称或数字 GID (仅适用于文件系统套接字)
  disableRateLimit: false                 # 关闭内置认证路由的速率限制及登录失败锁定机制 (默认 false)。
```

## 编译与使用

复制 `compose.yaml.example.example` 且重命名为 `compose.yaml`，
并根据需要修改配置

在项目根目录执行 `docker build -t sandbox-service:latest .` 构建镜像

在项目根目录执行 `docker save -o sandbox-service.tar sandbox-service:latest` 保存镜像

在项目根目录执行 `$in="sandbox-service.tar"; $out="$in.gz"; $src=[IO.File]::OpenRead($in); $dst=[IO.File]::Create($out); $gz=[IO.Compression.GZipStream]::new($dst,[IO.Compression.CompressionMode]::Compress); $src.CopyTo($gz); $gz.Dispose(); $dst.Dispose(); $src.Dispose() ` 压缩镜像

在项目根目录执行 `docker compose up -d`

对于测试环境，执行 `docker compose -f compose.test.yaml up -d`

如果没有修改默认的映射端口，则访问 `http://localhost:8080/docs` 查看 API 文档，
鉴权密码在 `compose.yaml` 中设置。

## 本地添加管理员账户

在容器内部运行 `python admin.py add <用户 ID>`。

## 约定的卷 (PVC) 的结构

```
/    # 根目录
    /filebrowser    # FileBrowser Quantum 持久化目录
    /filebrowser/config.yaml    # 上文中的配置文件
    /filebrowser/database.db    # 数据库文件

    /XXXXXX    # 用户ID
    /XXXXXX/YYYY-YYYY...    # 服务ID，无法直接使用
    /XXXXXX/YYYY-YYYY.../...    # 其他文件夹，只挂载文件夹至容器中
```
