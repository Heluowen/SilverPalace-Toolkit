; SilverPalace-Toolkit (白银之城侦探手账) Inno Setup 6 中文安装脚本
; P2-UI-04：安装目录与用户数据目录严格分离；卸载默认保留用户数据库与备份（除非用户主动勾选确认）

#ifndef MyAppVersion
  #define MyAppVersion "1.0.7"
#endif
#ifndef MySourceDir
  #define MySourceDir "..\dist\SilverPalace-Toolkit-v1.0.7-win64-portable"
#endif
#ifndef MyOutputDir
  #define MyOutputDir "..\dist"
#endif

[Setup]
AppId={{8F6D6E4E-1214-4C9A-9D5E-51A7E290F0B1}
AppName=白银之城侦探手账 (SilverPalace-Toolkit)
AppVersion={#MyAppVersion}
AppPublisher=SilverPalace-Toolkit Contributors
DefaultDirName={autopf}\SilverPalace-Toolkit
DefaultGroupName=白银之城侦探手账
DisableProgramGroupPage=yes
LicenseFile=..\LICENSE
SetupIconFile=..\assets\app_icon.ico
OutputDir={#MyOutputDir}
OutputBaseFilename=SilverPalace-Toolkit-v{#MyAppVersion}-win64-Setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式(&D)"; GroupDescription: "附加任务："; Flags: unchecked

[InstallDelete]
; 覆盖升级前先清空旧版 app 子目录，杜绝新旧 PyInstaller DLL/扩展模块混杂
Type: filesandordirs; Name: "{app}\app"

[Files]
Source: "{#MySourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\白银之城侦探手账"; Filename: "{app}\SilverPalace-Toolkit.exe"; WorkingDir: "{app}"; IconFilename: "{app}\SilverPalace-Toolkit.exe"
Name: "{autodesktop}\白银之城侦探手账"; Filename: "{app}\SilverPalace-Toolkit.exe"; WorkingDir: "{app}"; IconFilename: "{app}\SilverPalace-Toolkit.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\SilverPalace-Toolkit.exe"; Description: "立即启动白银之城侦探手账"; Flags: nowait postinstall skipifsilent

[Code]
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  UserDataDir: String;
  ProxyCaDir: String;
  ResultCode: Integer;
begin
  // 卸载默认保留用户数据库（{localappdata}\SilverPalace-Toolkit）
  // 同时检测并询问清理本机定向代理 CA 证书，避免卸载后残留受信任根证书
  if CurUninstallStep = usPostUninstall then
  begin
    UserDataDir := ExpandConstant('{localappdata}\SilverPalace-Toolkit');
    ProxyCaDir := UserDataDir + '\proxy_ca';
    if DirExists(ProxyCaDir) then
    begin
      if (not UninstallSilent) and (SuppressibleMsgBox(
        '检测到本机曾启用定向 HTTPS 代理抓取并安装过私有代理根证书：' + #13#10 +
        'SilverPalace-Toolkit Local Proxy CA' + #13#10 + #13#10 +
        '是否同时从当前用户受信任根证书库卸载该证书并清理代理证书目录？（推荐选择“是”）',
        mbConfirmation,
        MB_YESNO or MB_DEFBUTTON1,
        IDYES
      ) = IDYES) then
      begin
        Exec(
          ExpandConstant('{sys}\certutil.exe'),
          '-user -delstore Root "SilverPalace-Toolkit Local Proxy CA"',
          '',
          SW_HIDE,
          ewWaitUntilTerminated,
          ResultCode
        );
        DelTree(ProxyCaDir, True, True, True);
      end;
    end;

    if DirExists(UserDataDir) then
    begin
      if (not UninstallSilent) and (SuppressibleMsgBox(
        '卸载已完成。默认已保留您的破幕记录数据库与热备份文件：' + #13#10 +
        UserDataDir + #13#10 + #13#10 +
        '是否同时永久清除上述本地用户数据？（推荐选择“否”以保留抽卡历史）',
        mbConfirmation,
        MB_YESNO or MB_DEFBUTTON2,
        IDNO
      ) = IDYES) then
      begin
        DelTree(UserDataDir, True, True, True);
      end;
    end;
  end;
end;
