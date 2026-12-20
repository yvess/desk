@import <GrowlCappuccino/GrowlCappuccino.j>

@implementation TNGrowlCenter (DMGrowl)

// A message that stays until it is clicked, for errors and for what asks for
// something to be done. The lifetime is a setting of the center, not of one
// message, and it knows no "never": a week, and back to what it was.
- (void)pushStickyWithTitle:(CPString)aTitle message:(CPString)aMessage icon:(id)anIcon target:(id)aTarget action:(SEL)anAction actionParameters:(id)anObject
{
    var lifeTime = [self lifeDefaultTime];
    [self setLifeDefaultTime:7 * 24 * 3600];
    [self pushNotificationWithTitle:aTitle message:aMessage customIcon:anIcon target:aTarget action:anAction actionParameters:anObject];
    [self setLifeDefaultTime:lifeTime];
}

- (void)pushStickyErrorWithTitle:(CPString)aTitle message:(CPString)aMessage
{
    [self pushStickyWithTitle:aTitle message:aMessage icon:TNGrowlIconError target:nil action:nil actionParameters:nil];
}

@end
